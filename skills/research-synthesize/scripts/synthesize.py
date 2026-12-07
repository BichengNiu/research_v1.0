#!/usr/bin/env python3
"""Deterministic handoff and publication gate for research-synthesize (stdlib only)."""
import argparse
import html
from datetime import date
from urllib.parse import urlsplit
import re
import sys
import tempfile
from pathlib import Path

# The installed toolkit is one versioned distribution; Retrieve owns the shared contract.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'research-retrieve/scripts'))
from common import (VERSION as RETRIEVE_SKILL_VERSION, canonical, digest, decode, nonempty, atomic,
                    fields, sequence, safe_path, read_bytes, write_json, load_record, save_record,
                    seal as sealed, unseal, run_paths, ensure_available, distinct_contexts, cli_result)
import information
import increments
from retrieve import read_publication
from validate import normalize_number

VERSION = '0.5.1'
SCHEMA = 'synthesis-9'
METHODS = {'thematic', 'chronological', 'comparative', 'viewpoint', 'mechanism', 'theoretical'}
EID = r'E[0-9a-f]{24}'
CITE = re.compile(r'\[(' + EID + r')\]')
NOTE = re.compile(r'\[!([N][0-9]{3,})\]')
GROUP = re.compile(r'(?:\[' + EID + r'\])+')
INLINE = re.compile(GROUP.pattern + '|' + NOTE.pattern + r'|\*\*([^*]+)\*\*')
MARKER = re.compile(r'<!-- (P[0-9]{3,}) -->')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def strings(value, label, *, allow_empty=False):
    require(isinstance(value, list) and (allow_empty or bool(value)) and all(nonempty(x) for x in value),
            'invalid string list: ' + label)
    require(len(set(value)) == len(value), 'duplicate entries: ' + label)
    return value


def upstream(project, run):
    """Check the current producer's sealed publication; do not repeat semantic validation."""
    return snapshot_from_publication(run, read_publication(project,run))


def snapshot_from_publication(run, verified):
    """Build the synthesis input from a publication verified in this execution."""
    plan,audit,evidence,audit_hash=verified
    if not plan.get('selection'):
        raise ValueError('prepare a research selection from this atom catalog first')
    files=audit['files']; status=audit['status']; report=audit['report']; selection=plan['selection']
    # Semantic input identity: exclude execution action, cache metrics and run ID.
    identity={'inventory':plan['inventory'],'objective':selection['objective'],'evidence_hash':files['evidence.jsonl'],
              'jobs':[{k:j[k] for k in ('source','parse_checksum') if k in j} for j in plan['jobs']],
              'profiles':[{k:v for k,v in p.items() if k!='action'} for p in audit['profiles']],
              'status':status,'report_status':report['report_status'],'issues':audit['issues'],'report_issues':report['issues']}
    identity['selection'] = {k: v for k, v in selection.items() if k != 'review_receipts'}
    snapshot={'retrieve_run':run,'retrieve_version':RETRIEVE_SKILL_VERSION,
              'plan_hash':files['plan.json'],'audit_hash':audit_hash,
              'evidence_hash':files['evidence.jsonl'],'evidence_count':len(evidence),'input_identity':digest(canonical(identity)),
              'retrieval_status':status,'report_status':report['report_status'],'source_truth':'unverified',
              'objective':selection['objective'],'issues':audit['issues'],'report_issues':report['issues'],'web_captures':plan['web_captures']}
    return snapshot,evidence

def task_config(task):
    fields(task, ('objective', 'language', 'scope_confirmation', 'methods'), label='task')
    require(all(nonempty(task[k]) for k in ('objective','language','scope_confirmation')), 'missing task requirement')
    methods = strings(task['methods'], 'methods')
    require(set(methods) <= METHODS, 'unknown synthesis method')
    return task


def prepare(project, retrieve_run, run, task):
    snapshot, evidence = upstream(project, retrieve_run)
    return prepare_snapshot(project, run, task, snapshot, verification=information.verification_context(project, evidence, run=retrieve_run),
                            increment_context=increments.context(project, retrieve_run, evidence))


def prepare_snapshot(project, run, task, snapshot, *, verification=None, increment_context=None):
    """Internal handoff from an already verified snapshot in the same execution."""
    final, work = run_paths(project, run, 'synthesize')
    ensure_available(project,run)
    task = task_config(task)
    request = {'schema_version': SCHEMA, 'skill_version': VERSION, 'run': run,
               'input': snapshot, 'task': task}
    if verification:
        request['verification'] = verification
    if increment_context:
        request['increments'] = increment_context
    with tempfile.TemporaryDirectory(prefix='.prepare-', dir=work.parent) as tmp:
        prepared = Path(tmp) / 'request'
        prepared.mkdir()
        save_record(prepared / 'request.json', request)
        require(not work.exists() and not final.exists(), 'run already exists')
        prepared.rename(work)
    return {'status': 'prepared', 'work': str(work), 'input': snapshot, 'task': task}


def ids(value, pattern, label):
    result = strings(value, label)
    require(all(re.fullmatch(pattern, item) for item in result), 'invalid ID: ' + label)
    return set(result)


def chinese_number(n):
    digits = "零一二三四五六七八九"
    if n < 10:
        return digits[n]
    for base, unit in ((10000, "万"), (1000, "千"), (100, "百"), (10, "十")):
        if n >= base:
            q, r = divmod(n, base)
            prefix = ("" if base == 10 and q == 1 else chinese_number(q)) + unit
            if not r:
                return prefix
            tail = chinese_number(r)
            if r >= 10 and tail.startswith("十"):
                tail = "一" + tail
            return prefix + ("零" if r < base // 10 else "") + tail


def substantive(text):
    """Minimal lexical guard, not proof of semantic support."""
    return any(c.isalnum() for c in NOTE.sub('', CITE.sub('', text)))


LIST_ITEM = re.compile(r'^([-*]|[0-9]+\.) (.+)$')


def check_inline_syntax(text, *, bold=False):
    plain=re.sub(r'\*\*([^*]+)\*\*',r'\1',text) if bold else text
    plain=NOTE.sub('',CITE.sub('',plain))
    require(not re.search(r'[`*]|!\[|~~|(?<!\w)_+[^_\n]+_+(?!\w)|\]\s*\[|\\[!#*_[\]`]|^\s*\[[^\]]+\]:',plain), 'unsupported inline Markdown')


def parse_block(body, pid):
    """Limited candidate grammar; rejects unsupported block syntax."""
    lines = body.splitlines()
    if any('|' in line for line in lines):
        require(len(lines) >= 3 and all(line.startswith('|') and line.endswith('|') for line in lines),
                'invalid table structure: ' + pid)
        rows = [[cell.strip() for cell in line[1:-1].split('|')] for line in lines]
        require(all(len(row) == len(rows[0]) for row in rows), 'table column count mismatch: ' + pid)
        require(all(substantive(cell) for cell in rows[0]) and
                not any(CITE.search(cell) or NOTE.search(cell) for cell in rows[0]) and
                all(re.fullmatch(r':?-{3,}:?', cell) for cell in rows[1]), 'invalid table header/separator: ' + pid)
        for row in rows:
            for cell in row:
                check_inline_syntax(cell, bold=True)
        for row in rows[2:]:
            text = ' '.join(row)
            require(substantive(text) and CITE.search(text), 'table row needs content and evidence citation: ' + pid)
        return {'kind': 'table', 'rows': rows}
    matches = [LIST_ITEM.fullmatch(line) for line in lines]
    if any(re.match(r'^\s*(?:[-*+]|[0-9]+[.)])\s+', line) for line in lines):
        require(all(matches), 'invalid or nested list: ' + pid)
        items = [m.groups() for m in matches]
        ordered = items[0][0].endswith('.')
        require(all(mark.endswith('.') == ordered for mark, _ in items), 'mixed list types: ' + pid)
        if ordered:
            require([mark for mark, _ in items] == [str(i) + '.' for i in range(1, len(items)+1)], 'ordered list numbering: ' + pid)
        require(all(substantive(text) and CITE.search(text) for _, text in items), 'list item needs content and evidence citation: ' + pid)
        return {'kind': 'ol' if ordered else 'ul', 'items': items}
    require(substantive(body), 'citation-only block: ' + pid)
    return {'kind': 'paragraph', 'lines': lines}


def block_lines(block):
    if block['kind'] == 'table':
        return ['| ' + ' | '.join(row) + ' |' for row in block['rows']]
    if block['kind'] in {'ol', 'ul'}:
        return [mark + ' ' + text for mark, text in block['items']]
    return block['lines']


def parse_document(text, *, zh=False):
    """Validate and parse headings and mapped blocks once; publication reuses this structure."""
    blocks, tree, order, stack = {}, [], [], []
    supported = set()
    current, lines = None, []
    counts = [0, 0, 0]
    def flush():
        if current is not None:
            body = '\n'.join(lines).strip()
            require(nonempty(body), 'empty block ' + current)
            require(not re.search(r'(?m)^\s*$', body), 'one logical block per marker: ' + current)
            blocks[current] = parse_block(body, current)
            order.append(('block', current))
            supported.update(node['id'] for node in stack)
    require(re.match(r'^# \S', text.lstrip()), 'document must begin with its title')
    for line in text.strip('\r\n').splitlines():
        match = MARKER.fullmatch(line)
        if match:
            flush()
            current, lines = match[1], []
            require(current not in blocks, 'duplicate block ' + current)
        elif re.match(r'^#{1,6} \S', line):
            flush()
            current, lines = None, []
            hashes, title = line.split(' ', 1)
            require(not re.search(r'\s#+\s*$', title), 'closing heading hashes not supported')
            reject_manual_citations(title, 'heading')
            require(not re.search(EID,title), 'bare evidence ID in heading')
            check_inline_syntax(title)
            level = len(hashes)
            require(level <= 4, 'maximum three body heading levels (## through ####)')
            while stack and stack[-1]['level'] >= level:
                stack.pop()
            require(level == len(stack) + 1 and (level != 1 or not tree), 'heading level skipped or repeated document title')
            if level >= 2 and zh:
                index = level - 2
                counts[index] += 1
                counts[index+1:] = [0] * (2-index)
                cn = chinese_number(counts[index])
                prefix = (cn + '、', '（' + cn + '）', str(counts[index]) + '. ')[index]
                require(title.startswith(prefix) and bool(title[len(prefix):].strip()), 'incorrect heading numbering: expected ' + prefix)
            require(not CITE.search(line) and not NOTE.search(line) and not re.search(r'<!--|-->|<[/!?]?[A-Za-z]', line), 'citations/HTML not allowed in headings')
            node = {'id': f'heading-{len(tree)+1}', 'level':level, 'title':title, 'parent':stack[-1]['id'] if stack else None}
            tree.append(node)
            stack.append(node)
            order.append(('heading', node))
        elif not line.strip():
            if current is not None:
                lines.append(line)
        else:
            require(current is not None, 'unmapped Markdown content: ' + line[:80])
            require(not re.search(r'<!--|-->|<[/!?]?[A-Za-z]|`|!\[|^(?: {4}|\t)|^\s*~~~', line), 'unsupported HTML/comment/code/image/indent in body')
            require(not re.match(r'^\s*#{1,6}(?:\s|$)|^\s*(?:=+|-+|(?:\*\s*){3,}|(?:_\s*){3,})\s*$|^\s*>', line), 'unsupported heading or block syntax in body')
            if '|' not in line:
                check_inline_syntax(re.sub(r'^\* ', '',line),bold=True)
            lines.append(line)
    flush()
    # Every non-root heading must have a substantive descendant, not an empty shell.
    for node in tree[1:]:
        require(node['id'] in supported, 'heading without content: ' + node['title'])
    return {'blocks':blocks, 'tree':tree, 'order':order, 'text':text}


def count_length(text, metric):
    text = NOTE.sub('', CITE.sub('', text))
    if metric == 'han_characters':
        return len(re.findall(r'[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002FA1F\U00030000-\U000323AF]', text))
    if metric == 'words':
        return len(re.findall(r"[^\W_]+(?:[-’'][^\W_]+)*", text, re.UNICODE))
    raise ValueError("unknown body count metric")


def reject_manual_citations(text, label):
    # Catch common manual author-year and numeric citations, not all natural-language attribution.
    require(not re.search(r'[（(][^()（）\n]*[,，]\s*(?:[12]\d{3}[a-z]?|n\.d\.)(?=[\s;；,，)）])[^()（）\n]*[)）]|[\[［]\s*\d+(?:\s*[,，、–—-]\s*\d+)*\s*[\]］]', text, re.I),
            'manual citation not allowed in ' + label)


CLAIM_END = r'[。！？；;!?]+|\.(?=\s|$)'
CLAIM_BREAK = re.compile(CLAIM_END)
CLAIM_EDGE = re.compile(r'^[\s。！？；;!?.，,：:]*')


def claim_groups(text, label):
    """Lexical segmentation only; semantic atomicity and support remain host duties."""
    groups=list(GROUP.finditer(text))
    previous=0
    for group in groups:
        prefix=NOTE.sub('',text[previous:group.start()]).replace('**','')
        if previous:
            require(CLAIM_BREAK.match(prefix.lstrip()), 'claims must be separated by sentence punctuation: '+label)
        claim=CLAIM_EDGE.sub('',prefix)
        require(substantive(claim), 'citation cluster lacks a preceding claim: '+label)
        require(not CLAIM_BREAK.search(claim.rstrip()), 'uncited sentence or compound claim: '+label)
        require(not re.search(EID,CITE.sub('',claim)), 'bare evidence ID: '+label)
        previous=group.end()
    require(groups and not CLAIM_EDGE.sub('',NOTE.sub('',text[previous:]).replace('**','')), 'uncited trailing content: '+label)
    cited=[CITE.findall(g.group()) for g in groups]
    require(all(len(set(ids))==len(ids) for ids in cited), 'duplicate evidence in citation cluster: '+label)
    return cited


def block_claim_groups(block,label):
    if block['kind']=='table':
        # Row labels and cells provide context; every data row ends in its citation.
        rows=[]
        for row in block['rows'][2:]:
            pending=[]
            for cell in row:
                if GROUP.search(cell):
                    rows.append(' '.join([*pending,cell]))
                    pending=[]
                elif cell.strip():
                    pending.append(cell)
            require(not pending, 'uncited trailing table cell: '+label)
    elif block['kind'] in {'ol','ul'}:
        rows=[text for _,text in block['items']]
    else:
        rows=block['lines']
    return [group for row in rows for group in claim_groups(row,label)]


def validate_abstract(text, included, evidence):
    """Abstract repeats body-supported claims; never contributes to body coverage."""
    require(isinstance(text, str), 'abstract must be a string')
    if not included:
        require(text == '', 'empty body requires empty abstract')
        return
    require(nonempty(text) and text == text.strip() and '\n' not in text and '\r' not in text,
            'abstract must be one nonempty paragraph')
    require(not re.search(r'<!--|-->|<[^>]*>|\]\s*\(|\[\^|\[!N|^#', text),
            'abstract must be plain text with evidence citations only')
    refs = set(CITE.findall(text))
    plain = CITE.sub('', text)
    require(refs and refs <= included, 'abstract citations must refer to included body evidence')
    require(substantive(plain) and not re.search(r'\[E[^\]\n]*\]', plain), 'invalid abstract text/citation')
    reject_manual_citations(plain, 'abstract')
    check_inline_syntax(plain)
    for cited in claim_groups(text,'abstract'):
        check_claim_group(cited,evidence,'abstract')


def render_logic_tree(nodes, zh):
    """Static, navigable tree generated from validated headings; no new model claims."""
    children = {n['id']: [] for n in nodes}
    for n in nodes[1:]:
        children[n['parent']].append(n)
    def link(n):
        return '<a href="#'+n['id']+'">'+html.escape(n['title'])+'</a>'
    def branches(n):
        items = children[n['id']]
        if not items:
            return ''
        return '<ul>'+''.join('<li><div class="logic-node">'+link(c)+'</div>'+branches(c)+'</li>' for c in items)+'</ul>'
    name = '逻辑架构图' if zh else 'Logic structure'
    label = '由正文标题生成；点击节点跳转至对应章节。连线表示层级支撑关系，不表示因果关系。' if zh else 'Generated from the headings. Select a node to jump to its section. Links denote hierarchy, not causality.'
    if len(nodes)==1:
        label = '正文未设置分级标题，仅显示总标题。' if zh else 'No section headings; only the document title is shown.'
    root = nodes[0]
    section = '<section class="logic-map"><h2>'+name+'</h2><p class="logic-caption">'+label+'</p><div class="logic-tree"><div class="logic-root">'+link(root)+'</div>'+branches(root)+'</div></section>'
    # Portable outline in Markdown; same labels, anchors, order as HTML.
    md = ['','## '+name,'',label,'']
    md.extend('  '*(n['level']-1)+'- '+link(n) for n in nodes)
    return md, section


def validate_review(review):
    fields(review, ('method','origin','coverage_note','fidelity_note','unresolved'), ('first_context','second_context'), label='semantic review')
    if review['method']=='independent_context':
        require(distinct_contexts(review), 'independent review requires distinct context identifiers')
    require(review['method'] in {'same_context','independent_context'} and all(nonempty(review[k]) for k in ('origin','coverage_note','fidelity_note')), 'missing semantic review provenance/notes')
    require(sequence(review['unresolved'], 'unresolved') == [], 'unresolved semantic review issues; revise before finish')


class InvalidAbstract(ValueError):
    """The candidate's abstract failed structural or citation validation."""


def numeric_meaning(atom):
    """Conservative direction/type of the exact source occurrence; never change its value."""
    quote, literal = atom.get('quote'), atom.get('value_literal')
    start, offset = atom.get('value_start'), atom.get('quote_start')
    if not isinstance(quote, str) or not isinstance(literal, str) or not literal or type(start) is not int or type(offset) is not int:
        return None
    pos = start - offset
    if pos < 0 or quote[pos:pos+len(literal)] != literal:
        return None
    left = quote[max(0, pos-80):pos]
    # Only the immediately governing expression is eligible; a mixed/ambiguous
    # clause is not enough to infer direction from an unrelated verb.
    qualifier = r'(?:约|近|大约|超过|不足|至少|至多|逾|了|\s)*'
    english = r'(?:\s+(?:by|about|approximately|over|at least|at an annual rate of|at a rate of))*\s*'
    if re.search(r'(?:下降|下跌|减少|收缩|降低|负增长)' + qualifier + r'



# The model supplies each substantive claim once; numbering and citations are derived.
def draft_text(value, label):
    require(nonempty(value) and '\n' not in value and '\r' not in value and
            not re.search(r'<!--|-->|[\[\]<>|]|^#', value), 'invalid plain text: ' + label)
    return value.strip()


def render_claims(claims, evidence, zh, *, add_unit=None):
    parts = []
    for claim in sequence(claims, 'claims'):
        fields(claim, ('text','evidence_ids') if add_unit is None else ('text','evidence_ids','relation'),
               () if add_unit is None else ('note',), label='claim')
        statement = draft_text(claim['text'], 'claim')
        text = statement.rstrip('。！？；;!?.，,：:').rstrip()
        require(substantive(text), 'empty claim')
        refs = ids(claim['evidence_ids'], EID, 'claim')
        require(refs <= evidence.keys(), 'unknown claim evidence')
        marker = add_unit(claim, statement) if add_unit is not None else ''
        parts.append(text + ''.join('[' + eid + ']' for eid in claim['evidence_ids']) + marker)
    if not parts:
        return ''
    return ('；' if zh else '; ').join(parts) + ('。' if zh else '.')


def compile_block(block, evidence, zh, units, notes, *, unit_offset=0, note_offset=0):
    """Create a single mapped block; each claim is used exactly once."""
    kind = block.get('kind') if isinstance(block, dict) else None
    def add_unit(claim, text):
        uid = f'S{unit_offset + len(units)+1:03}'
        units.append(dict(id=uid, statement=text, evidence_ids=claim['evidence_ids'],
                          relation=draft_text(claim['relation'], 'relation')))
        if 'note' not in claim:
            return ''
        nid = f'N{note_offset + len(notes)+1:03}'
        notes.append(dict(id=nid, text=draft_text(claim['note'], 'note')))
        return '[!' + nid + ']'

    def render(claims):
        value = render_claims(claims, evidence, zh, add_unit=add_unit)
        require(bool(value), 'body block needs a claim')
        return value

    if kind == 'paragraph':
        fields(block, ('kind','claims'), label='paragraph')
        return render(block['claims'])
    if kind in {'ul','ol'}:
        fields(block, ('kind','items'), label='list')
        return '\n'.join(('- ' if kind == 'ul' else f'{i}. ') + render(item)
                         for i,item in enumerate(sequence(block['items'],'items'),1))
    if kind == 'table':
        fields(block, ('kind','headers','rows'), label='table')
        headers = [draft_text(v,'table header') for v in sequence(block['headers'],'headers')]
        require(bool(headers), 'table needs headers')
        rows = [headers, ['---']*len(headers)]
        for row in sequence(block['rows'],'rows'):
            require(isinstance(row,list) and len(row)==len(headers), 'table column count mismatch')
            rows.append([draft_text(cell,'table label') if isinstance(cell,str) else render(cell)
                         for cell in row])
        return '\n'.join('| ' + ' | '.join(row) + ' |' for row in rows)
    raise ValueError('invalid draft block kind')


def compile_draft(draft, evidence, task, review):
    fields(draft, ('title','blocks','abstract','important_evidence','omissions','limitations'), label='draft')
    zh = task['language'].lower().startswith('zh')
    title = draft_text(draft['title'],'title')
    lines, units, paragraphs, notes = ['# ' + title], [], [], []
    counts = [0,0,0]
    for block in sequence(draft['blocks'],'blocks'):
        if isinstance(block,dict) and block.get('kind') == 'heading':
            fields(block, ('kind','level','title'), label='heading')
            level = block['level']
            require(type(level) is int and 2<=level<=4, 'invalid heading level')
            text = draft_text(block['title'],'heading')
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
    used = {}
    for unit in units:
        for eid in unit['evidence_ids']:
            used[eid] = max(used.get(eid,0),len(unit['evidence_ids']))
    important = set(strings(draft['important_evidence'],'important evidence',allow_empty=True))
    require(important <= evidence.keys(), 'unknown important evidence')
    omissions = draft['omissions']
    require(isinstance(omissions,dict) and set(omissions)==set(evidence)-set(used) and
            all(nonempty(v) for v in omissions.values()), 'omissions must explain every unused evidence ID')
    dispositions = {eid: dict(status='merged' if used[eid]>1 else 'included',important=eid in important)
                    if eid in used else dict(status='omitted',important=eid in important,reason=omissions[eid])
                    for eid in evidence}
    abstract = render_claims(draft['abstract'], evidence, zh)
    candidate = dict(abstract=abstract,units=units,paragraphs=paragraphs,notes=notes,
                     dispositions=dispositions,limitations=draft['limitations'],review=review,references=[])
    return candidate, '\n\n'.join(lines)+'\n'


def validate_candidate(candidate, document, evidence, task):
    fields(candidate, ('units','dispositions','paragraphs','review','limitations','references','notes','abstract'), label='candidate')
    units = {}
    reverse = {eid: set() for eid in evidence}
    for u in sequence(candidate['units'], 'units'):
        fields(u, ('id','statement','evidence_ids','relation'), label='unit')
        uid = u['id']
        require(isinstance(uid, str) and re.fullmatch(r'S[0-9]{3,}', uid) and uid not in units, 'invalid/duplicate unit ID')
        require(nonempty(u['statement']) and nonempty(u['relation']), 'missing unit statement/relation')
        refs = ids(u['evidence_ids'], EID, uid)
        require(refs <= evidence.keys(), 'unknown evidence in ' + uid)
        units[uid] = refs
        for eid in refs:
            reverse[eid].add(uid)
    dispositions = candidate['dispositions']
    require(isinstance(dispositions, dict) and dispositions.keys() == evidence.keys(), 'dispositions must cover exactly all input evidence')
    for eid, d in dispositions.items():
        fields(d, ('status','important'), ('reason',), 'disposition ' + eid)
        require(type(d['important']) is bool, 'importance must be boolean: ' + eid)
        refs = reverse[eid]
        if d['status'] == 'omitted':
            require(not refs and nonempty(d.get('reason')), 'omitted evidence needs reason and no unit: ' + eid)
        else:
            require(d['status'] in {'included','merged'} and refs and 'reason' not in d, 'invalid inclusion disposition: ' + eid)
            if d['status'] == 'merged':
                require(any(len(units[uid]) > 1 for uid in refs), 'merged evidence needs a multi-evidence unit: ' + eid)
    blocks = document['blocks']
    used_units = set()
    seen = set()
    for p in sequence(candidate['paragraphs'], 'paragraphs'):
        fields(p, ('id','unit_ids'), label='paragraph')
        pid = p['id']
        require(isinstance(pid, str) and pid in blocks and pid not in seen, 'unknown/duplicate paragraph')
        refs = ids(p['unit_ids'], r'S[0-9]{3,}', pid)
        require(refs <= units.keys(), 'unknown unit in ' + pid)
        text = '\n'.join(block_lines(blocks[pid]))
        reject_manual_citations(CITE.sub('', text), pid)
        groups=block_claim_groups(blocks[pid],pid)
        require(len(groups)==len(p['unit_ids']), 'one citation cluster required per claim unit: '+pid
                + f" ({len(groups)} clusters, {len(p['unit_ids'])} units)")
        for uid,cited in zip(p['unit_ids'],groups):
            require(set(cited)==units[uid], 'citation cluster/claim mismatch: '+pid)
            check_claim_group(cited,evidence,pid)
        # Catch malformed bracket-style references as well as valid-looking unknown IDs.
        require(not re.search(r'\[\^?E[0-9A-Fa-f][^\]\n]*\]', CITE.sub('', text)), 'malformed evidence citation: ' + pid)
        seen.add(pid)
        used_units.update(refs)
    require(seen == blocks.keys() and used_units == units.keys(), 'unmapped paragraph or unused unit')
    require(list(blocks) == [p['id'] for p in candidate['paragraphs']], 'paragraph order mismatch')
    # A no-evidence/no-inclusion result is explicit, not a fabricated factual paragraph.
    review = candidate['review']
    validate_review(review)
    strings(candidate['limitations'], 'limitations', allow_empty=True)
    included = {eid for eid, d in dispositions.items() if d['status'] != 'omitted'}
    try:
        validate_abstract(candidate['abstract'], included, evidence)
    except ValueError as exc:
        raise InvalidAbstract(str(exc)) from exc
    important={eid for eid,d in dispositions.items() if d['important']}
    require(not important or bool(important & included), 'all important evidence omitted; revise task scope or candidate')
    tree = document['tree']
    validate_publication(candidate, document['text'], evidence, included)
    metric = 'han_characters' if task['language'].lower().startswith('zh') else 'words'
    count = count_length('\n'.join(line for b in blocks.values() for line in block_lines(b)), metric)
    omitted = {eid for eid, d in dispositions.items() if d['status'] == 'omitted'}
    return {'body_length': {'metric': metric, 'count': count}, 'evidence_count': len(evidence),
            'disposition_count': len(dispositions), 'disposition_coverage': 1.0 if evidence else None,
            'important_count': len(important), 'important_included_count': len(important - omitted),
            'important_inclusion_rate': len(important - omitted) / len(important) if important else None,
            'omitted_count': len(omitted), 'paragraph_count': len(blocks), 'unit_count': len(units),
            'abstract_length': {'metric': metric, 'count': count_length(candidate['abstract'],metric)},
            'logic_node_count': len(tree)}


def validate_publication(candidate, markdown, evidence, included):
    mapped = set()
    identities = set()
    urls=set()
    for r in sequence(candidate['references'], 'references'):
        fields(r, ('author','date','title','provenance','evidence_ids'), ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'), 'reference')
        for key in ('author','date','title'):
            require(r[key] is None or nonempty(r[key]), 'invalid reference ' + key)
        for key in ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'):
            require(key not in r or nonempty(r[key]), 'invalid optional reference ' + key)
        require(not any(re.search(r'\[!N|\[E[0-9a-f]{24}\]|\*\*', v) for k, v in r.items() if isinstance(v, str) and k not in {'url','provenance'}), 'reserved inline marker in bibliography metadata')
        require(nonempty(r['provenance']), 'reference metadata provenance required')
        require(r['title'] or r.get('description'), 'missing title requires factual bracketed description')
        require(not r.get('short_author') or r['author'], 'short author requires known author')
        kind = r.get('type', 'report')
        require(kind in {'report','book','journal_article','chapter','webpage'}, 'unsupported reference type')
        allowed = {'report':{'edition'},'book':{'edition'},'journal_article':{'container','volume','issue','pages'},'chapter':{'container','editors','pages','edition'},'webpage':set()}[kind]
        require(set(r) & {'container','volume','issue','pages','editors','edition'} <= allowed, 'metadata fields incompatible with reference type')
        if kind in {'journal_article','chapter'}:
            require(nonempty(r.get('container')), 'container title required for journal/chapter')
        if kind == 'chapter':
            require(nonempty(r.get('editors')), 'chapter editor(s) required')
        d = r['date']
        if d:
            require(re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', d), 'invalid publication date')
            date.fromisoformat(d + ('-01-01' if len(d)==4 else '-01' if len(d)==7 else ''))
        if r.get('url'):
            u = urlsplit(r['url'])
            require(u.scheme in {'http','https'} and u.netloc and not u.username and not u.password and not any(c.isspace() for c in r['url']), 'unsafe bibliography URL')
            url_id=u._replace(fragment='').geturl()
            require(url_id not in urls, 'duplicate bibliography URL; merge evidence IDs')
            urls.add(url_id)
        refs = ids(r['evidence_ids'], EID, 'reference evidence')
        require(refs <= included and not refs & mapped, 'reference evidence must map once to an included evidence ID')
        mapped.update(refs)
        for eid in refs:
            known = evidence[eid].get('publication_date')
            if known and re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', known):
                require(d and (d.startswith(known) or known.startswith(d)), 'reference date conflicts with evidence: ' + eid)
        normalized=lambda v: re.sub(r'\s+','',v or '').strip('《》').casefold()
        ident = (normalized(r.get('author')),normalized(r.get('title') or r.get('description')),r.get('date'),normalized(r.get('container')),r.get('volume'),r.get('issue'),r.get('pages'),r.get('edition'))
        require(ident not in identities, 'duplicate bibliography work; merge evidence IDs')
        identities.add(ident)
    require(mapped == included, 'bibliography must cover all and only included evidence')
    notes = {}
    for n in sequence(candidate['notes'], 'notes'):
        fields(n, ('id','text'), label='note')
        require(isinstance(n['id'], str) and re.fullmatch(r'N[0-9]{3,}', n['id']) and n['id'] not in notes and nonempty(n['text']), 'invalid note')
        require(not CITE.search(n['text']) and not NOTE.search(n['text']), 'notes cannot hide unmapped evidence or nest notes')
        notes[n['id']] = n['text']
    markers = NOTE.findall(markdown)
    require(len(markers) == len(set(markers)) and set(markers) == notes.keys(), 'note markers must match notes one-to-one')
    require('[!N' not in NOTE.sub('', markdown), 'malformed note marker')
    # Candidate is plain Markdown; generated links are exclusively owned by the renderer.
    require(not re.search(r'\]\s*\(|\[\^|<[^\n]*>', MARKER.sub('', markdown)), 'candidate links, footnotes or HTML are not allowed')


def render_publication(candidate, document, evidence, task, snapshot):
    """Render reference-level links from evidence IDs; preserve the evidence chain in JSON."""
    zh = task['language'].lower().startswith('zh')
    refs = sorted(candidate['references'], key=lambda r: ((r['author'] or r['title'] or r.get('description','')).casefold(), r['date'] or '', (r['title'] or r.get('description','')).casefold()))
    by_eid = {}
    groups = {}
    for r in refs:
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        groups.setdefault(key, []).append(r)
    def suffix(i):
        out = ''
        while i >= 0:
            out = chr(97+i%26)+out
            i = i//26-1
        return out
    published = []
    positions={id(r):i for group in groups.values() for i,r in enumerate(group)}
    for i, r in enumerate(refs, 1):
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        siblings = groups[key]
        year = key[1] + (('-' if key[1]=='n.d.' else '') + suffix(positions[id(r)]) if len(siblings)>1 else '')
        item = {**r, 'number':i, 'anchor':f'ref-{i}', 'citation_year':year, 'citation_author':r.get('short_author') or key[0]}
        published.append(item)
        for eid in r['evidence_ids']:
            by_eid[eid] = item
    notes = {n['id']: n['text'] for n in candidate['notes']}
    note_order = NOTE.findall(document['text'])
    notices = list(candidate['limitations'])
    if snapshot['retrieval_status']=='blocked':
        notices.insert(0, '上游检索未完成，本文仅为部分材料。' if zh else 'Upstream retrieval is blocked; this is a partial synthesis.')
        notices.extend(snapshot['issues']+snapshot['report_issues'])
    elif snapshot['retrieval_status']=='provisional':
        notices.append('上游检索复查为暂定结果，未进行独立复查。' if zh else 'Upstream review is provisional, not independent.')
    if candidate['review']['method'] == 'same_context':
        notices.append('综合复查在同一上下文完成，尚未独立复查。' if zh else 'Synthesis was reviewed in the same context, not independently.')
    if not candidate['units']:
        notices.append('未纳入有效证据，不能据此断言相关事实不存在。' if zh else 'No evidence included; this does not establish absence of facts.')
    notices.append('依据检索快照综合，来源主张未经独立事实核查。' if zh else 'Based on the retrieval snapshot; source claims not independently fact-checked.')
    for eid, d in candidate['dispositions'].items():
        if d['status']=='omitted' and d['important']:
            notices.append(('未纳入重要证据 ' if zh else 'Important omitted evidence ') + eid + ': ' + d['reason'])
    general = ' '.join(dict.fromkeys(notices))
    note_order = ['general'] + note_order
    notes['general'] = general
    note_num = {n:i for i,n in enumerate(note_order,1)}
    def esc(s): return html.escape(str(s), quote=True)
    def note_link(n):
        i = note_num[n]
        label = ('注' if zh else 'n') + str(i)
        return f'<sup><a id="note-back-{i}" href="#note-{i}" title="Note {i}">[{label}]</a></sup>'
    citation_groups = []
    claim_ids={p['id']:p['unit_ids'] for p in candidate['paragraphs']}
    claim_cursor=iter(())
    # One generated token per citation cluster; multiple works refer to the SAME claim.
    def citation(match):
        eids = list(dict.fromkeys(CITE.findall(match.group())))
        rows = sorted({by_eid[e]['number']:by_eid[e] for e in eids}.values(),key=lambda r:r['number'])
        j = len(citation_groups)+1
        citation_groups.append({'id':f'C{j:03}', 'paragraph_id':current, 'unit_id':next(claim_cursor), 'evidence_ids':eids,'reference_numbers':[r['number'] for r in rows]})
        if len(rows)==1:
            r=rows[0]
            return f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">（{esc(r["citation_author"])}, {esc(r["citation_year"])}）</a>' if zh else f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">({esc(r["citation_author"])}, {esc(r["citation_year"])})</a>'
        names = {r['citation_author'] for r in rows}
        name = by_eid[eids[0]]['citation_author'] + (('等' if zh else ' et al.') if len(names)>1 else '')
        nums = ', '.join(f'<a href="#{r["anchor"]}">{r["number"]}</a>' for r in rows)
        label = f'（{esc(name)}）' if zh else f'({esc(name)})'
        return f'<span class="citation" id="cite-{j}">{label}<sup>[{nums}]</sup></span>'
    current = None
    tree = document['tree']
    md_lines, html_lines = [], []
    def inline(line):
        # Interpret only original input tokens; never reprocess generated HTML.
        parts, end = [], 0
        for match in INLINE.finditer(line):
            parts.append(esc(line[end:match.start()]))
            if match[1]:
                parts.append(note_link(match[1]))
            elif match[2]:
                parts.append('<strong>' + inline(match[2]) + '</strong>')
            else:
                parts.append(citation(match))
            end = match.end()
        parts.append(esc(line[end:]))
        return ''.join(parts)

    for kind, value in document['order']:
        if kind == 'heading':
            current = None
            level, content = value['level'], esc(value['title'])
            if level == 1:
                content += note_link('general')
            anchor = '<a id="'+value['id']+'"></a>'
            md_lines.extend([anchor, '', '#'*level+' '+content, ''])
            html_lines.append(anchor+f'<h{level}>{content}</h{level}>')
            if level == 1:
                # Abstract's validated evidence IDs remain in candidate/JSON only.
                abstract_title = '摘要' if zh else 'Abstract'
                abstract = CITE.sub('', candidate['abstract']) or ('本次未纳入有效证据，无法形成实质性综合摘要。' if zh else 'No evidence was included; a substantive abstract cannot be produced.')
                abstract_html = esc(abstract)
                md_lines.extend(['---', '', '**'+abstract_title+'**', '', ('\u3000\u3000' if zh else '')+abstract_html, '', '---', ''])
                html_lines.append('<section class="abstract"><h2>'+abstract_title+'</h2><p>'+abstract_html+'</p></section>')
                diagram_md, diagram_html = render_logic_tree(tree, zh)
                md_lines.extend(diagram_md + ['', '---', ''])
                html_lines.append(diagram_html)
            continue
        current = value
        claim_cursor=iter(claim_ids[current])
        block = document['blocks'][current]
        # Parse once, render each citation once, share rendered cells/items across formats.
        md_lines.append(f'<!-- {current} -->')
        if block['kind'] == 'table':
            rows = [[inline(cell) for cell in row] for row in block['rows']]
            def cells(row, tag):
                return '<tr>'+''.join(f'<{tag}>{v}</{tag}>' for v in row)+'</tr>'
            html_lines.append('<table><thead>'+cells(rows[0],'th')+'</thead><tbody>'+''.join(cells(row,'td') for row in rows[2:])+'</tbody></table>')
            lines = ['| ' + ' | '.join(row) + ' |' for row in rows]
        elif block['kind'] in {'ol', 'ul'}:
            tag = block['kind']
            items = [(mark, inline(text)) for mark, text in block['items']]
            html_lines.append(f'<{tag}>'+''.join('<li>'+text+'</li>' for _,text in items)+f'</{tag}>')
            lines = [mark + ' ' + text for mark,text in items]
        else:
            lines = [inline(line) for line in block['lines']]
            lines[0] = lines[0].lstrip(' \t\u3000') if zh else lines[0]
            html_lines.append('<p class="body-paragraph">'+'<br>'.join(lines)+'</p>')
            if zh:
                lines[0] = '\u3000\u3000' + lines[0]
        md_lines.extend(lines + [''])
    note_heading='附注' if zh else 'Notes'
    ref_heading='参考文献' if zh else 'References'
    md_lines.extend(['','## '+note_heading,''])
    html_lines.append(f'<section class="notes"><h2>{note_heading}</h2>')
    for n in note_order:
        i=note_num[n]
        label = ('注' if zh else 'n') + str(i)
        line=f'<p id="note-{i}"><sup>[{label}]</sup> {esc(notes[n])} <a href="#note-back-{i}" aria-label="Back">↩</a></p>'
        md_lines.append(line); html_lines.append(line)
    html_lines.append('</section>')
    md_lines.extend(['','## '+ref_heading,''])
    html_lines.append(f'<section class="references"><h2>{ref_heading}</h2>')
    for r in published:
        # APA-style report entries, known fields only. Missing title uses bracket description, not a fabricated title.
        kind = r.get('type','report')
        title = (esc(r['title']) if kind in {'journal_article','chapter'} else f'<i>{esc(r["title"])}</i>') if r['title'] else f'[{esc(r["description"])}]'
        if r.get('edition') and kind != 'chapter': title+=' ('+esc(r['edition'])+')'
        d=r['date']; year=r['citation_year']
        when=year
        if d and len(d)>4 and kind in {'report','webpage'}:
            dt=date.fromisoformat(d+('-01' if len(d)==7 else ''))
            when=year+', '+dt.strftime('%B')+(f' {dt.day}' if len(d)==10 else '')
        if r['author']: entry=f'{esc(r["author"])}. ({esc(when)}). {title}.'
        else: entry=f'{title}. ({esc(when)}).'
        if kind == 'journal_article':
            entry+=' <i>'+esc(r['container'])+'</i>'
            if r.get('volume'): entry+=', <i>'+esc(r['volume'])+'</i>'
            if r.get('issue'): entry+='('+esc(r['issue'])+')'
            if r.get('pages'): entry+=', '+esc(r['pages'])
            entry+='.'
        elif kind == 'chapter':
            entry+=' In '+esc(r['editors'])+', <i>'+esc(r['container'])+'</i>'
            extras=([r['edition']] if r.get('edition') else [])+(['pp. '+r['pages']] if r.get('pages') else [])
            if extras: entry+=' ('+esc(', '.join(extras))+')'
            entry+='.'
        if kind!='journal_article' and r.get('publisher') and r['publisher']!=r['author']: entry+=' '+esc(r['publisher'])+'.'
        if r.get('url'): entry+=f' <a href="{esc(r["url"])}">{esc(r["url"])}</a>'
        line=f'<p id="{r["anchor"]}" class="reference"><span class="refnum">[{r["number"]}]</span> {entry}</p>'
        md_lines.append(line); html_lines.append(line)
        # Provenance and exact quote/location remain available without cluttering the reference line.
        detail='<details><summary>'+('来源定位与原始证据' if zh else 'Source locations and evidence')+'</summary><p>'+esc(r['provenance'])+'</p><ul>'
        for eid in r['evidence_ids']:
            e=evidence[eid]; detail+=f'<li><code>{esc(eid)}</code> · {esc(e["source"])} · {esc(e["location"])}<br>{esc(e["quote"])}</li>'
        detail+='</ul></details>'
        html_lines.append(detail)
    if not published:
        line='本次无引用文献。' if zh else 'No references cited.'
        md_lines.append(line); html_lines.append('<p>'+line+'</p>')
    html_lines.append('</section>')
    css='''body{font:17px/1.85 system-ui,"Noto Sans CJK SC",sans-serif;color:#20252b;max-width:850px;margin:48px auto;padding:0 24px}h1{font-size:1.9em;line-height:1.4}h2{font-size:1.3em;margin-top:1.8em}h3{font-size:1.13em;margin-top:1.45em}h4{font-size:1.02em;margin-top:1.2em}h2,h3,h4{line-height:1.5;margin-bottom:.65em}p{margin:0 0 1.1em}html:lang(zh) p.body-paragraph{text-indent:2em}a{color:#245d88;text-decoration:none}a:hover{text-decoration:underline}sup{font-size:.72em}section.notes,section.references{border-top:1px solid #d4d9df;margin-top:2em;font-size:.88em}.reference{padding-left:2em;text-indent:-2em;overflow-wrap:anywhere}.refnum{color:#66717d}details{font-size:.85em;color:#52606b;margin:-.7em 0 1.2em 2em}summary{cursor:pointer}li{overflow-wrap:anywhere}:target{background:#fff1bf;scroll-margin-top:20px}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:6px} @media print{body{margin:0;max-width:none}details{display:none}}'''
    css += ' .abstract{padding:1em 0 1.2em;border-top:1px solid #d4d9df;margin:1.5em 0 0}.abstract h2{font-size:1.05em;margin:0 0 .55em}.abstract p{margin:0}html:lang(zh) .abstract p{text-indent:2em}.logic-map{margin:0 0 2em;padding:1.2em 0;border-block:1px solid #d4d9df}.logic-map h2{margin:0 0 .3em}.logic-caption{color:#52606b;font-size:.82em}.logic-tree{font-size:.89em;line-height:1.55}.logic-root,.logic-node{border:1px solid #c4ced9;background:white;border-radius:6px;padding:.65em .8em;overflow-wrap:anywhere}.logic-root{background:#e5edf6;border-color:#97b0c8;font-weight:650;text-align:center}.logic-tree a{color:#223b54;display:block}.logic-tree ul{list-style:none;margin:0;padding:0 0 0 1.15em}.logic-tree li{position:relative;padding:.65em 0 0 1em;border-left:1.5px solid #95a9bd}.logic-tree li::before{content:"";position:absolute;left:0;top:1.65em;width:1em;border-top:1.5px solid #95a9bd}.logic-tree li:last-child{border-left:0}.logic-tree li:last-child::after{content:"";position:absolute;left:0;top:0;height:1.65em;border-left:1.5px solid #95a9bd}.logic-tree>ul>li>.logic-node{background:#edf2f7;font-weight:600}.logic-tree>ul>li>ul>li>.logic-node{font-weight:500}.logic-tree>ul>li>ul>li>ul>li>.logic-node{font-size:.94em}.logic-node:hover,.logic-root:hover{border-color:#245d88}.logic-tree li{overflow-wrap:break-word} @media print{.logic-node,.logic-root{break-inside:avoid}}'
    page=f'<!doctype html><html lang="{esc(task["language"])}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(task["objective"])}</title><style>{css}</style></head><body>'+ '\n'.join(html_lines)+'</body></html>\n'
    return '\n'.join(md_lines)+'\n', page, {'references':published,'citation_groups':citation_groups,'notes':[{'number':note_num[n],'id':n,'text':notes[n]} for n in note_order], 'logic_tree':tree}


def finish(project, run):
    final, work = run_paths(project, run, 'synthesize')
    require(not final.exists() and work.is_dir(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    require(request.get('schema_version') == SCHEMA and request.get('skill_version') == VERSION and request.get('run') == run, 'unsupported/mismatched prepared run')
    task = task_config(request['task'])
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(snapshot == request['input'], 'upstream changed since prepare; create new run')
    information.validate_context(request.get('verification', {}), evidence)
    if request.get('increments') and request['increments'] != increments.context(project, request['input']['retrieve_run'], evidence):
        raise ValueError('frozen increment context changed')
    candidate = decode(read_bytes(work / 'candidate.json'))
    markdown = read_bytes(work / 'candidate.md').decode('utf-8')
    document = parse_document(markdown, zh=task['language'].lower().startswith('zh'))
    stats = validate_candidate(candidate, document, evidence, task)
    synthesis_status = 'passed' if candidate['review']['method'] == 'independent_context' else 'provisional'
    status = min((snapshot['retrieval_status'], synthesis_status), key=('blocked', 'provisional', 'passed').index)
    md, page, publication = render_publication(candidate, document, evidence, task, snapshot)
    output = md.encode('utf-8')
    page = page.encode('utf-8')
    result = {**request, **{k: candidate[k] for k in ('abstract','units','dispositions','paragraphs','review','limitations')},
              'publication': publication, 'audit': {'status': status, 'synthesis_status': synthesis_status,
              'structural_status': 'passed', 'semantic_review': 'host_reported', 'source_truth': 'unverified',
              **stats, 'markdown_hash': digest(output), 'html_hash': digest(page)}}
    # Single writer. Publish all three files together by renaming a new directory on the same filesystem.
    with tempfile.TemporaryDirectory(prefix='.publish-', dir=final.parent) as tmp:
        publish = Path(tmp) / 'result'
        publish.mkdir()
        (publish / 'synthesis.md').write_bytes(output)
        (publish / 'synthesis.html').write_bytes(page)
        write_json(publish / 'synthesis.json', sealed(result))
        require(not final.exists(), 'output already exists')
        publish.rename(final)
    # Keep non-final working records only on failure. Never delete arbitrary user files.
    cleanup_errors = []
    for name in ('request.json','candidate.json','candidate.md'):
        try:
            (work / name).unlink()
        except OSError as exc:
            cleanup_errors.append(str(exc))
    try:
        work.rmdir()
    except OSError as exc:
        cleanup_errors.append(str(exc))
    return {'status': status, 'output': str(final), **result['audit'], 'cleanup_warnings': cleanup_errors}


def reuse(project, retrieve_run, run, task):
    """Check one existing publication against the requested snapshot; never write or relabel it."""
    return _reuse(project, retrieve_run, run, task)


def _reuse(project, retrieve_run, run, task, *, verified=None, historical=False):
    folder, _ = run_paths(project, run, 'synthesize')
    result = unseal(decode(read_bytes(folder / 'synthesis.json')))
    require(result.get('schema_version') == SCHEMA and result.get('skill_version') == VERSION and result.get('run') == run, 'unsupported/mismatched published run')
    require({p.name for p in folder.iterdir()}=={'synthesis.json','synthesis.md','synthesis.html'}, 'unexpected/missing publication files')
    for entry in folder.iterdir(): require(safe_path(entry).is_file(), 'invalid publication file')
    original = result['input']['retrieve_run']
    origin_snapshot,evidence = verified if verified is not None and original == retrieve_run else upstream(project,original)
    require(origin_snapshot==result['input'], 'original upstream changed')
    fields(result, ('schema_version','skill_version','run','input','task','abstract','units','dispositions','paragraphs','review','limitations','publication','audit'), ('verification','increments'), label='publication')
    information.validate_context(result.get('verification', {}), evidence)
    if result.get('increments') and result['increments'] != increments.context(project, original, evidence):
        raise ValueError('frozen increment context changed')
    require(isinstance(result['dispositions'],dict) and set(result['dispositions'])==set(evidence), 'published disposition coverage mismatch')
    audit = result['audit']
    validate_review(result['review'])
    review = result['review']['method']
    stage = 'passed' if review == 'independent_context' else 'provisional'
    status = min((origin_snapshot['retrieval_status'], stage), key=('blocked','provisional','passed').index)
    require(audit.get('status') == status and audit.get('synthesis_status') == stage and audit.get('structural_status') == 'passed' and audit.get('source_truth') == 'unverified', 'invalid published audit')
    for name, field in (('synthesis.md','markdown_hash'), ('synthesis.html','html_hash')):
        require(digest(read_bytes(folder / name)) == audit[field], 'published output hash mismatch: ' + name)
    task=task_config(task)
    snapshot=origin_snapshot if original==retrieve_run else (verified[0] if verified is not None else upstream(project,retrieve_run)[0])
    if task != result['task']: return {'status':'not_applicable','reason':'task_changed','run':run}
    if snapshot['input_identity']!=result['input']['input_identity']: return {'status':'not_applicable','reason':'input_changed','run':run}
    if not historical and information.verification_context(project, evidence, run=retrieve_run) != result.get('verification', {}):
        return {'status':'not_applicable','reason':'verification_changed','run':run}
    if not historical and increments.context(project, retrieve_run, evidence) != result.get('increments', {}):
        return {'status':'not_applicable','reason':'increments_changed','run':run}
    return {'status': status, 'run': run, 'retrieve_run': original, 'requested_retrieve_run':retrieve_run,'requested_web_captures':snapshot['web_captures'],'output': str(folder)}


def compile_file(project, run, path):
    """Compile a reviewed standalone host draft against the frozen upstream."""
    final, work = run_paths(project, run, 'synthesize')
    require(work.is_dir() and not final.exists(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(request['input'] == snapshot, 'upstream changed since prepare')
    obj = decode(read_bytes(Path(path)))
    fields(obj, ('draft','review','references'), label='reviewed draft')
    candidate, markdown = compile_draft(obj['draft'], evidence, request['task'], obj['review'])
    candidate['references'] = obj['references']
    validate_candidate(candidate, parse_document(markdown, zh=request['task']['language'].lower().startswith('zh')),
                       evidence, request['task'])
    write_json(work / 'candidate.json', candidate, overwrite=True)
    atomic(work / 'candidate.md', markdown.encode('utf-8'))
    return {'status':'prepared','work':str(work)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('prepare','compile','finish','reuse'):
        p = sub.add_parser(name)
        p.add_argument('--project', required=True)
        p.add_argument('--run', required=True)
        if name == 'compile':
            p.add_argument('--draft', required=True)
        elif name != 'finish':
            p.add_argument('--retrieve-run', required=True)
            p.add_argument('--task', required=True)
    args = parser.parse_args()
    def operation():
        if args.command == 'finish':
            return finish(args.project,args.run)
        if args.command == 'compile':
            return compile_file(args.project,args.run,args.draft)
        operation = prepare if args.command == 'prepare' else reuse
        return operation(args.project,args.retrieve_run,args.run,decode(read_bytes(Path(args.task))))
    return cli_result(operation)


if __name__ == '__main__':
    sys.exit(main())
, left) or re.search(r'\b(?:decreased|declined|fell|dropped|contracted|shrank|decrease|decline)' + english + r'



# The model supplies each substantive claim once; numbering and citations are derived.
def draft_text(value, label):
    require(nonempty(value) and '\n' not in value and '\r' not in value and
            not re.search(r'<!--|-->|[\[\]<>|]|^#', value), 'invalid plain text: ' + label)
    return value.strip()


def render_claims(claims, evidence, zh, *, add_unit=None):
    parts = []
    for claim in sequence(claims, 'claims'):
        fields(claim, ('text','evidence_ids') if add_unit is None else ('text','evidence_ids','relation'),
               () if add_unit is None else ('note',), label='claim')
        statement = draft_text(claim['text'], 'claim')
        text = statement.rstrip('。！？；;!?.，,：:').rstrip()
        require(substantive(text), 'empty claim')
        refs = ids(claim['evidence_ids'], EID, 'claim')
        require(refs <= evidence.keys(), 'unknown claim evidence')
        marker = add_unit(claim, statement) if add_unit is not None else ''
        parts.append(text + ''.join('[' + eid + ']' for eid in claim['evidence_ids']) + marker)
    if not parts:
        return ''
    return ('；' if zh else '; ').join(parts) + ('。' if zh else '.')


def compile_block(block, evidence, zh, units, notes, *, unit_offset=0, note_offset=0):
    """Create a single mapped block; each claim is used exactly once."""
    kind = block.get('kind') if isinstance(block, dict) else None
    def add_unit(claim, text):
        uid = f'S{unit_offset + len(units)+1:03}'
        units.append(dict(id=uid, statement=text, evidence_ids=claim['evidence_ids'],
                          relation=draft_text(claim['relation'], 'relation')))
        if 'note' not in claim:
            return ''
        nid = f'N{note_offset + len(notes)+1:03}'
        notes.append(dict(id=nid, text=draft_text(claim['note'], 'note')))
        return '[!' + nid + ']'

    def render(claims):
        value = render_claims(claims, evidence, zh, add_unit=add_unit)
        require(bool(value), 'body block needs a claim')
        return value

    if kind == 'paragraph':
        fields(block, ('kind','claims'), label='paragraph')
        return render(block['claims'])
    if kind in {'ul','ol'}:
        fields(block, ('kind','items'), label='list')
        return '\n'.join(('- ' if kind == 'ul' else f'{i}. ') + render(item)
                         for i,item in enumerate(sequence(block['items'],'items'),1))
    if kind == 'table':
        fields(block, ('kind','headers','rows'), label='table')
        headers = [draft_text(v,'table header') for v in sequence(block['headers'],'headers')]
        require(bool(headers), 'table needs headers')
        rows = [headers, ['---']*len(headers)]
        for row in sequence(block['rows'],'rows'):
            require(isinstance(row,list) and len(row)==len(headers), 'table column count mismatch')
            rows.append([draft_text(cell,'table label') if isinstance(cell,str) else render(cell)
                         for cell in row])
        return '\n'.join('| ' + ' | '.join(row) + ' |' for row in rows)
    raise ValueError('invalid draft block kind')


def compile_draft(draft, evidence, task, review):
    fields(draft, ('title','blocks','abstract','important_evidence','omissions','limitations'), label='draft')
    zh = task['language'].lower().startswith('zh')
    title = draft_text(draft['title'],'title')
    lines, units, paragraphs, notes = ['# ' + title], [], [], []
    counts = [0,0,0]
    for block in sequence(draft['blocks'],'blocks'):
        if isinstance(block,dict) and block.get('kind') == 'heading':
            fields(block, ('kind','level','title'), label='heading')
            level = block['level']
            require(type(level) is int and 2<=level<=4, 'invalid heading level')
            text = draft_text(block['title'],'heading')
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
    used = {}
    for unit in units:
        for eid in unit['evidence_ids']:
            used[eid] = max(used.get(eid,0),len(unit['evidence_ids']))
    important = set(strings(draft['important_evidence'],'important evidence',allow_empty=True))
    require(important <= evidence.keys(), 'unknown important evidence')
    omissions = draft['omissions']
    require(isinstance(omissions,dict) and set(omissions)==set(evidence)-set(used) and
            all(nonempty(v) for v in omissions.values()), 'omissions must explain every unused evidence ID')
    dispositions = {eid: dict(status='merged' if used[eid]>1 else 'included',important=eid in important)
                    if eid in used else dict(status='omitted',important=eid in important,reason=omissions[eid])
                    for eid in evidence}
    abstract = render_claims(draft['abstract'], evidence, zh)
    candidate = dict(abstract=abstract,units=units,paragraphs=paragraphs,notes=notes,
                     dispositions=dispositions,limitations=draft['limitations'],review=review,references=[])
    return candidate, '\n\n'.join(lines)+'\n'


def validate_candidate(candidate, document, evidence, task):
    fields(candidate, ('units','dispositions','paragraphs','review','limitations','references','notes','abstract'), label='candidate')
    units = {}
    reverse = {eid: set() for eid in evidence}
    for u in sequence(candidate['units'], 'units'):
        fields(u, ('id','statement','evidence_ids','relation'), label='unit')
        uid = u['id']
        require(isinstance(uid, str) and re.fullmatch(r'S[0-9]{3,}', uid) and uid not in units, 'invalid/duplicate unit ID')
        require(nonempty(u['statement']) and nonempty(u['relation']), 'missing unit statement/relation')
        refs = ids(u['evidence_ids'], EID, uid)
        require(refs <= evidence.keys(), 'unknown evidence in ' + uid)
        units[uid] = refs
        for eid in refs:
            reverse[eid].add(uid)
    dispositions = candidate['dispositions']
    require(isinstance(dispositions, dict) and dispositions.keys() == evidence.keys(), 'dispositions must cover exactly all input evidence')
    for eid, d in dispositions.items():
        fields(d, ('status','important'), ('reason',), 'disposition ' + eid)
        require(type(d['important']) is bool, 'importance must be boolean: ' + eid)
        refs = reverse[eid]
        if d['status'] == 'omitted':
            require(not refs and nonempty(d.get('reason')), 'omitted evidence needs reason and no unit: ' + eid)
        else:
            require(d['status'] in {'included','merged'} and refs and 'reason' not in d, 'invalid inclusion disposition: ' + eid)
            if d['status'] == 'merged':
                require(any(len(units[uid]) > 1 for uid in refs), 'merged evidence needs a multi-evidence unit: ' + eid)
    blocks = document['blocks']
    used_units = set()
    seen = set()
    for p in sequence(candidate['paragraphs'], 'paragraphs'):
        fields(p, ('id','unit_ids'), label='paragraph')
        pid = p['id']
        require(isinstance(pid, str) and pid in blocks and pid not in seen, 'unknown/duplicate paragraph')
        refs = ids(p['unit_ids'], r'S[0-9]{3,}', pid)
        require(refs <= units.keys(), 'unknown unit in ' + pid)
        text = '\n'.join(block_lines(blocks[pid]))
        reject_manual_citations(CITE.sub('', text), pid)
        groups=block_claim_groups(blocks[pid],pid)
        require(len(groups)==len(p['unit_ids']), 'one citation cluster required per claim unit: '+pid
                + f" ({len(groups)} clusters, {len(p['unit_ids'])} units)")
        for uid,cited in zip(p['unit_ids'],groups):
            require(set(cited)==units[uid], 'citation cluster/claim mismatch: '+pid)
            check_claim_group(cited,evidence,pid)
        # Catch malformed bracket-style references as well as valid-looking unknown IDs.
        require(not re.search(r'\[\^?E[0-9A-Fa-f][^\]\n]*\]', CITE.sub('', text)), 'malformed evidence citation: ' + pid)
        seen.add(pid)
        used_units.update(refs)
    require(seen == blocks.keys() and used_units == units.keys(), 'unmapped paragraph or unused unit')
    require(list(blocks) == [p['id'] for p in candidate['paragraphs']], 'paragraph order mismatch')
    # A no-evidence/no-inclusion result is explicit, not a fabricated factual paragraph.
    review = candidate['review']
    validate_review(review)
    strings(candidate['limitations'], 'limitations', allow_empty=True)
    included = {eid for eid, d in dispositions.items() if d['status'] != 'omitted'}
    try:
        validate_abstract(candidate['abstract'], included, evidence)
    except ValueError as exc:
        raise InvalidAbstract(str(exc)) from exc
    important={eid for eid,d in dispositions.items() if d['important']}
    require(not important or bool(important & included), 'all important evidence omitted; revise task scope or candidate')
    tree = document['tree']
    validate_publication(candidate, document['text'], evidence, included)
    metric = 'han_characters' if task['language'].lower().startswith('zh') else 'words'
    count = count_length('\n'.join(line for b in blocks.values() for line in block_lines(b)), metric)
    omitted = {eid for eid, d in dispositions.items() if d['status'] == 'omitted'}
    return {'body_length': {'metric': metric, 'count': count}, 'evidence_count': len(evidence),
            'disposition_count': len(dispositions), 'disposition_coverage': 1.0 if evidence else None,
            'important_count': len(important), 'important_included_count': len(important - omitted),
            'important_inclusion_rate': len(important - omitted) / len(important) if important else None,
            'omitted_count': len(omitted), 'paragraph_count': len(blocks), 'unit_count': len(units),
            'abstract_length': {'metric': metric, 'count': count_length(candidate['abstract'],metric)},
            'logic_node_count': len(tree)}


def validate_publication(candidate, markdown, evidence, included):
    mapped = set()
    identities = set()
    urls=set()
    for r in sequence(candidate['references'], 'references'):
        fields(r, ('author','date','title','provenance','evidence_ids'), ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'), 'reference')
        for key in ('author','date','title'):
            require(r[key] is None or nonempty(r[key]), 'invalid reference ' + key)
        for key in ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'):
            require(key not in r or nonempty(r[key]), 'invalid optional reference ' + key)
        require(not any(re.search(r'\[!N|\[E[0-9a-f]{24}\]|\*\*', v) for k, v in r.items() if isinstance(v, str) and k not in {'url','provenance'}), 'reserved inline marker in bibliography metadata')
        require(nonempty(r['provenance']), 'reference metadata provenance required')
        require(r['title'] or r.get('description'), 'missing title requires factual bracketed description')
        require(not r.get('short_author') or r['author'], 'short author requires known author')
        kind = r.get('type', 'report')
        require(kind in {'report','book','journal_article','chapter','webpage'}, 'unsupported reference type')
        allowed = {'report':{'edition'},'book':{'edition'},'journal_article':{'container','volume','issue','pages'},'chapter':{'container','editors','pages','edition'},'webpage':set()}[kind]
        require(set(r) & {'container','volume','issue','pages','editors','edition'} <= allowed, 'metadata fields incompatible with reference type')
        if kind in {'journal_article','chapter'}:
            require(nonempty(r.get('container')), 'container title required for journal/chapter')
        if kind == 'chapter':
            require(nonempty(r.get('editors')), 'chapter editor(s) required')
        d = r['date']
        if d:
            require(re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', d), 'invalid publication date')
            date.fromisoformat(d + ('-01-01' if len(d)==4 else '-01' if len(d)==7 else ''))
        if r.get('url'):
            u = urlsplit(r['url'])
            require(u.scheme in {'http','https'} and u.netloc and not u.username and not u.password and not any(c.isspace() for c in r['url']), 'unsafe bibliography URL')
            url_id=u._replace(fragment='').geturl()
            require(url_id not in urls, 'duplicate bibliography URL; merge evidence IDs')
            urls.add(url_id)
        refs = ids(r['evidence_ids'], EID, 'reference evidence')
        require(refs <= included and not refs & mapped, 'reference evidence must map once to an included evidence ID')
        mapped.update(refs)
        for eid in refs:
            known = evidence[eid].get('publication_date')
            if known and re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', known):
                require(d and (d.startswith(known) or known.startswith(d)), 'reference date conflicts with evidence: ' + eid)
        normalized=lambda v: re.sub(r'\s+','',v or '').strip('《》').casefold()
        ident = (normalized(r.get('author')),normalized(r.get('title') or r.get('description')),r.get('date'),normalized(r.get('container')),r.get('volume'),r.get('issue'),r.get('pages'),r.get('edition'))
        require(ident not in identities, 'duplicate bibliography work; merge evidence IDs')
        identities.add(ident)
    require(mapped == included, 'bibliography must cover all and only included evidence')
    notes = {}
    for n in sequence(candidate['notes'], 'notes'):
        fields(n, ('id','text'), label='note')
        require(isinstance(n['id'], str) and re.fullmatch(r'N[0-9]{3,}', n['id']) and n['id'] not in notes and nonempty(n['text']), 'invalid note')
        require(not CITE.search(n['text']) and not NOTE.search(n['text']), 'notes cannot hide unmapped evidence or nest notes')
        notes[n['id']] = n['text']
    markers = NOTE.findall(markdown)
    require(len(markers) == len(set(markers)) and set(markers) == notes.keys(), 'note markers must match notes one-to-one')
    require('[!N' not in NOTE.sub('', markdown), 'malformed note marker')
    # Candidate is plain Markdown; generated links are exclusively owned by the renderer.
    require(not re.search(r'\]\s*\(|\[\^|<[^\n]*>', MARKER.sub('', markdown)), 'candidate links, footnotes or HTML are not allowed')


def render_publication(candidate, document, evidence, task, snapshot):
    """Render reference-level links from evidence IDs; preserve the evidence chain in JSON."""
    zh = task['language'].lower().startswith('zh')
    refs = sorted(candidate['references'], key=lambda r: ((r['author'] or r['title'] or r.get('description','')).casefold(), r['date'] or '', (r['title'] or r.get('description','')).casefold()))
    by_eid = {}
    groups = {}
    for r in refs:
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        groups.setdefault(key, []).append(r)
    def suffix(i):
        out = ''
        while i >= 0:
            out = chr(97+i%26)+out
            i = i//26-1
        return out
    published = []
    positions={id(r):i for group in groups.values() for i,r in enumerate(group)}
    for i, r in enumerate(refs, 1):
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        siblings = groups[key]
        year = key[1] + (('-' if key[1]=='n.d.' else '') + suffix(positions[id(r)]) if len(siblings)>1 else '')
        item = {**r, 'number':i, 'anchor':f'ref-{i}', 'citation_year':year, 'citation_author':r.get('short_author') or key[0]}
        published.append(item)
        for eid in r['evidence_ids']:
            by_eid[eid] = item
    notes = {n['id']: n['text'] for n in candidate['notes']}
    note_order = NOTE.findall(document['text'])
    notices = list(candidate['limitations'])
    if snapshot['retrieval_status']=='blocked':
        notices.insert(0, '上游检索未完成，本文仅为部分材料。' if zh else 'Upstream retrieval is blocked; this is a partial synthesis.')
        notices.extend(snapshot['issues']+snapshot['report_issues'])
    elif snapshot['retrieval_status']=='provisional':
        notices.append('上游检索复查为暂定结果，未进行独立复查。' if zh else 'Upstream review is provisional, not independent.')
    if candidate['review']['method'] == 'same_context':
        notices.append('综合复查在同一上下文完成，尚未独立复查。' if zh else 'Synthesis was reviewed in the same context, not independently.')
    if not candidate['units']:
        notices.append('未纳入有效证据，不能据此断言相关事实不存在。' if zh else 'No evidence included; this does not establish absence of facts.')
    notices.append('依据检索快照综合，来源主张未经独立事实核查。' if zh else 'Based on the retrieval snapshot; source claims not independently fact-checked.')
    for eid, d in candidate['dispositions'].items():
        if d['status']=='omitted' and d['important']:
            notices.append(('未纳入重要证据 ' if zh else 'Important omitted evidence ') + eid + ': ' + d['reason'])
    general = ' '.join(dict.fromkeys(notices))
    note_order = ['general'] + note_order
    notes['general'] = general
    note_num = {n:i for i,n in enumerate(note_order,1)}
    def esc(s): return html.escape(str(s), quote=True)
    def note_link(n):
        i = note_num[n]
        label = ('注' if zh else 'n') + str(i)
        return f'<sup><a id="note-back-{i}" href="#note-{i}" title="Note {i}">[{label}]</a></sup>'
    citation_groups = []
    claim_ids={p['id']:p['unit_ids'] for p in candidate['paragraphs']}
    claim_cursor=iter(())
    # One generated token per citation cluster; multiple works refer to the SAME claim.
    def citation(match):
        eids = list(dict.fromkeys(CITE.findall(match.group())))
        rows = sorted({by_eid[e]['number']:by_eid[e] for e in eids}.values(),key=lambda r:r['number'])
        j = len(citation_groups)+1
        citation_groups.append({'id':f'C{j:03}', 'paragraph_id':current, 'unit_id':next(claim_cursor), 'evidence_ids':eids,'reference_numbers':[r['number'] for r in rows]})
        if len(rows)==1:
            r=rows[0]
            return f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">（{esc(r["citation_author"])}, {esc(r["citation_year"])}）</a>' if zh else f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">({esc(r["citation_author"])}, {esc(r["citation_year"])})</a>'
        names = {r['citation_author'] for r in rows}
        name = by_eid[eids[0]]['citation_author'] + (('等' if zh else ' et al.') if len(names)>1 else '')
        nums = ', '.join(f'<a href="#{r["anchor"]}">{r["number"]}</a>' for r in rows)
        label = f'（{esc(name)}）' if zh else f'({esc(name)})'
        return f'<span class="citation" id="cite-{j}">{label}<sup>[{nums}]</sup></span>'
    current = None
    tree = document['tree']
    md_lines, html_lines = [], []
    def inline(line):
        # Interpret only original input tokens; never reprocess generated HTML.
        parts, end = [], 0
        for match in INLINE.finditer(line):
            parts.append(esc(line[end:match.start()]))
            if match[1]:
                parts.append(note_link(match[1]))
            elif match[2]:
                parts.append('<strong>' + inline(match[2]) + '</strong>')
            else:
                parts.append(citation(match))
            end = match.end()
        parts.append(esc(line[end:]))
        return ''.join(parts)

    for kind, value in document['order']:
        if kind == 'heading':
            current = None
            level, content = value['level'], esc(value['title'])
            if level == 1:
                content += note_link('general')
            anchor = '<a id="'+value['id']+'"></a>'
            md_lines.extend([anchor, '', '#'*level+' '+content, ''])
            html_lines.append(anchor+f'<h{level}>{content}</h{level}>')
            if level == 1:
                # Abstract's validated evidence IDs remain in candidate/JSON only.
                abstract_title = '摘要' if zh else 'Abstract'
                abstract = CITE.sub('', candidate['abstract']) or ('本次未纳入有效证据，无法形成实质性综合摘要。' if zh else 'No evidence was included; a substantive abstract cannot be produced.')
                abstract_html = esc(abstract)
                md_lines.extend(['---', '', '**'+abstract_title+'**', '', ('\u3000\u3000' if zh else '')+abstract_html, '', '---', ''])
                html_lines.append('<section class="abstract"><h2>'+abstract_title+'</h2><p>'+abstract_html+'</p></section>')
                diagram_md, diagram_html = render_logic_tree(tree, zh)
                md_lines.extend(diagram_md + ['', '---', ''])
                html_lines.append(diagram_html)
            continue
        current = value
        claim_cursor=iter(claim_ids[current])
        block = document['blocks'][current]
        # Parse once, render each citation once, share rendered cells/items across formats.
        md_lines.append(f'<!-- {current} -->')
        if block['kind'] == 'table':
            rows = [[inline(cell) for cell in row] for row in block['rows']]
            def cells(row, tag):
                return '<tr>'+''.join(f'<{tag}>{v}</{tag}>' for v in row)+'</tr>'
            html_lines.append('<table><thead>'+cells(rows[0],'th')+'</thead><tbody>'+''.join(cells(row,'td') for row in rows[2:])+'</tbody></table>')
            lines = ['| ' + ' | '.join(row) + ' |' for row in rows]
        elif block['kind'] in {'ol', 'ul'}:
            tag = block['kind']
            items = [(mark, inline(text)) for mark, text in block['items']]
            html_lines.append(f'<{tag}>'+''.join('<li>'+text+'</li>' for _,text in items)+f'</{tag}>')
            lines = [mark + ' ' + text for mark,text in items]
        else:
            lines = [inline(line) for line in block['lines']]
            lines[0] = lines[0].lstrip(' \t\u3000') if zh else lines[0]
            html_lines.append('<p class="body-paragraph">'+'<br>'.join(lines)+'</p>')
            if zh:
                lines[0] = '\u3000\u3000' + lines[0]
        md_lines.extend(lines + [''])
    note_heading='附注' if zh else 'Notes'
    ref_heading='参考文献' if zh else 'References'
    md_lines.extend(['','## '+note_heading,''])
    html_lines.append(f'<section class="notes"><h2>{note_heading}</h2>')
    for n in note_order:
        i=note_num[n]
        label = ('注' if zh else 'n') + str(i)
        line=f'<p id="note-{i}"><sup>[{label}]</sup> {esc(notes[n])} <a href="#note-back-{i}" aria-label="Back">↩</a></p>'
        md_lines.append(line); html_lines.append(line)
    html_lines.append('</section>')
    md_lines.extend(['','## '+ref_heading,''])
    html_lines.append(f'<section class="references"><h2>{ref_heading}</h2>')
    for r in published:
        # APA-style report entries, known fields only. Missing title uses bracket description, not a fabricated title.
        kind = r.get('type','report')
        title = (esc(r['title']) if kind in {'journal_article','chapter'} else f'<i>{esc(r["title"])}</i>') if r['title'] else f'[{esc(r["description"])}]'
        if r.get('edition') and kind != 'chapter': title+=' ('+esc(r['edition'])+')'
        d=r['date']; year=r['citation_year']
        when=year
        if d and len(d)>4 and kind in {'report','webpage'}:
            dt=date.fromisoformat(d+('-01' if len(d)==7 else ''))
            when=year+', '+dt.strftime('%B')+(f' {dt.day}' if len(d)==10 else '')
        if r['author']: entry=f'{esc(r["author"])}. ({esc(when)}). {title}.'
        else: entry=f'{title}. ({esc(when)}).'
        if kind == 'journal_article':
            entry+=' <i>'+esc(r['container'])+'</i>'
            if r.get('volume'): entry+=', <i>'+esc(r['volume'])+'</i>'
            if r.get('issue'): entry+='('+esc(r['issue'])+')'
            if r.get('pages'): entry+=', '+esc(r['pages'])
            entry+='.'
        elif kind == 'chapter':
            entry+=' In '+esc(r['editors'])+', <i>'+esc(r['container'])+'</i>'
            extras=([r['edition']] if r.get('edition') else [])+(['pp. '+r['pages']] if r.get('pages') else [])
            if extras: entry+=' ('+esc(', '.join(extras))+')'
            entry+='.'
        if kind!='journal_article' and r.get('publisher') and r['publisher']!=r['author']: entry+=' '+esc(r['publisher'])+'.'
        if r.get('url'): entry+=f' <a href="{esc(r["url"])}">{esc(r["url"])}</a>'
        line=f'<p id="{r["anchor"]}" class="reference"><span class="refnum">[{r["number"]}]</span> {entry}</p>'
        md_lines.append(line); html_lines.append(line)
        # Provenance and exact quote/location remain available without cluttering the reference line.
        detail='<details><summary>'+('来源定位与原始证据' if zh else 'Source locations and evidence')+'</summary><p>'+esc(r['provenance'])+'</p><ul>'
        for eid in r['evidence_ids']:
            e=evidence[eid]; detail+=f'<li><code>{esc(eid)}</code> · {esc(e["source"])} · {esc(e["location"])}<br>{esc(e["quote"])}</li>'
        detail+='</ul></details>'
        html_lines.append(detail)
    if not published:
        line='本次无引用文献。' if zh else 'No references cited.'
        md_lines.append(line); html_lines.append('<p>'+line+'</p>')
    html_lines.append('</section>')
    css='''body{font:17px/1.85 system-ui,"Noto Sans CJK SC",sans-serif;color:#20252b;max-width:850px;margin:48px auto;padding:0 24px}h1{font-size:1.9em;line-height:1.4}h2{font-size:1.3em;margin-top:1.8em}h3{font-size:1.13em;margin-top:1.45em}h4{font-size:1.02em;margin-top:1.2em}h2,h3,h4{line-height:1.5;margin-bottom:.65em}p{margin:0 0 1.1em}html:lang(zh) p.body-paragraph{text-indent:2em}a{color:#245d88;text-decoration:none}a:hover{text-decoration:underline}sup{font-size:.72em}section.notes,section.references{border-top:1px solid #d4d9df;margin-top:2em;font-size:.88em}.reference{padding-left:2em;text-indent:-2em;overflow-wrap:anywhere}.refnum{color:#66717d}details{font-size:.85em;color:#52606b;margin:-.7em 0 1.2em 2em}summary{cursor:pointer}li{overflow-wrap:anywhere}:target{background:#fff1bf;scroll-margin-top:20px}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:6px} @media print{body{margin:0;max-width:none}details{display:none}}'''
    css += ' .abstract{padding:1em 0 1.2em;border-top:1px solid #d4d9df;margin:1.5em 0 0}.abstract h2{font-size:1.05em;margin:0 0 .55em}.abstract p{margin:0}html:lang(zh) .abstract p{text-indent:2em}.logic-map{margin:0 0 2em;padding:1.2em 0;border-block:1px solid #d4d9df}.logic-map h2{margin:0 0 .3em}.logic-caption{color:#52606b;font-size:.82em}.logic-tree{font-size:.89em;line-height:1.55}.logic-root,.logic-node{border:1px solid #c4ced9;background:white;border-radius:6px;padding:.65em .8em;overflow-wrap:anywhere}.logic-root{background:#e5edf6;border-color:#97b0c8;font-weight:650;text-align:center}.logic-tree a{color:#223b54;display:block}.logic-tree ul{list-style:none;margin:0;padding:0 0 0 1.15em}.logic-tree li{position:relative;padding:.65em 0 0 1em;border-left:1.5px solid #95a9bd}.logic-tree li::before{content:"";position:absolute;left:0;top:1.65em;width:1em;border-top:1.5px solid #95a9bd}.logic-tree li:last-child{border-left:0}.logic-tree li:last-child::after{content:"";position:absolute;left:0;top:0;height:1.65em;border-left:1.5px solid #95a9bd}.logic-tree>ul>li>.logic-node{background:#edf2f7;font-weight:600}.logic-tree>ul>li>ul>li>.logic-node{font-weight:500}.logic-tree>ul>li>ul>li>ul>li>.logic-node{font-size:.94em}.logic-node:hover,.logic-root:hover{border-color:#245d88}.logic-tree li{overflow-wrap:break-word} @media print{.logic-node,.logic-root{break-inside:avoid}}'
    page=f'<!doctype html><html lang="{esc(task["language"])}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(task["objective"])}</title><style>{css}</style></head><body>'+ '\n'.join(html_lines)+'</body></html>\n'
    return '\n'.join(md_lines)+'\n', page, {'references':published,'citation_groups':citation_groups,'notes':[{'number':note_num[n],'id':n,'text':notes[n]} for n in note_order], 'logic_tree':tree}


def finish(project, run):
    final, work = run_paths(project, run, 'synthesize')
    require(not final.exists() and work.is_dir(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    require(request.get('schema_version') == SCHEMA and request.get('skill_version') == VERSION and request.get('run') == run, 'unsupported/mismatched prepared run')
    task = task_config(request['task'])
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(snapshot == request['input'], 'upstream changed since prepare; create new run')
    information.validate_context(request.get('verification', {}), evidence)
    if request.get('increments') and request['increments'] != increments.context(project, request['input']['retrieve_run'], evidence):
        raise ValueError('frozen increment context changed')
    candidate = decode(read_bytes(work / 'candidate.json'))
    markdown = read_bytes(work / 'candidate.md').decode('utf-8')
    document = parse_document(markdown, zh=task['language'].lower().startswith('zh'))
    stats = validate_candidate(candidate, document, evidence, task)
    synthesis_status = 'passed' if candidate['review']['method'] == 'independent_context' else 'provisional'
    status = min((snapshot['retrieval_status'], synthesis_status), key=('blocked', 'provisional', 'passed').index)
    md, page, publication = render_publication(candidate, document, evidence, task, snapshot)
    output = md.encode('utf-8')
    page = page.encode('utf-8')
    result = {**request, **{k: candidate[k] for k in ('abstract','units','dispositions','paragraphs','review','limitations')},
              'publication': publication, 'audit': {'status': status, 'synthesis_status': synthesis_status,
              'structural_status': 'passed', 'semantic_review': 'host_reported', 'source_truth': 'unverified',
              **stats, 'markdown_hash': digest(output), 'html_hash': digest(page)}}
    # Single writer. Publish all three files together by renaming a new directory on the same filesystem.
    with tempfile.TemporaryDirectory(prefix='.publish-', dir=final.parent) as tmp:
        publish = Path(tmp) / 'result'
        publish.mkdir()
        (publish / 'synthesis.md').write_bytes(output)
        (publish / 'synthesis.html').write_bytes(page)
        write_json(publish / 'synthesis.json', sealed(result))
        require(not final.exists(), 'output already exists')
        publish.rename(final)
    # Keep non-final working records only on failure. Never delete arbitrary user files.
    cleanup_errors = []
    for name in ('request.json','candidate.json','candidate.md'):
        try:
            (work / name).unlink()
        except OSError as exc:
            cleanup_errors.append(str(exc))
    try:
        work.rmdir()
    except OSError as exc:
        cleanup_errors.append(str(exc))
    return {'status': status, 'output': str(final), **result['audit'], 'cleanup_warnings': cleanup_errors}


def reuse(project, retrieve_run, run, task):
    """Check one existing publication against the requested snapshot; never write or relabel it."""
    return _reuse(project, retrieve_run, run, task)


def _reuse(project, retrieve_run, run, task, *, verified=None, historical=False):
    folder, _ = run_paths(project, run, 'synthesize')
    result = unseal(decode(read_bytes(folder / 'synthesis.json')))
    require(result.get('schema_version') == SCHEMA and result.get('skill_version') == VERSION and result.get('run') == run, 'unsupported/mismatched published run')
    require({p.name for p in folder.iterdir()}=={'synthesis.json','synthesis.md','synthesis.html'}, 'unexpected/missing publication files')
    for entry in folder.iterdir(): require(safe_path(entry).is_file(), 'invalid publication file')
    original = result['input']['retrieve_run']
    origin_snapshot,evidence = verified if verified is not None and original == retrieve_run else upstream(project,original)
    require(origin_snapshot==result['input'], 'original upstream changed')
    fields(result, ('schema_version','skill_version','run','input','task','abstract','units','dispositions','paragraphs','review','limitations','publication','audit'), ('verification','increments'), label='publication')
    information.validate_context(result.get('verification', {}), evidence)
    if result.get('increments') and result['increments'] != increments.context(project, original, evidence):
        raise ValueError('frozen increment context changed')
    require(isinstance(result['dispositions'],dict) and set(result['dispositions'])==set(evidence), 'published disposition coverage mismatch')
    audit = result['audit']
    validate_review(result['review'])
    review = result['review']['method']
    stage = 'passed' if review == 'independent_context' else 'provisional'
    status = min((origin_snapshot['retrieval_status'], stage), key=('blocked','provisional','passed').index)
    require(audit.get('status') == status and audit.get('synthesis_status') == stage and audit.get('structural_status') == 'passed' and audit.get('source_truth') == 'unverified', 'invalid published audit')
    for name, field in (('synthesis.md','markdown_hash'), ('synthesis.html','html_hash')):
        require(digest(read_bytes(folder / name)) == audit[field], 'published output hash mismatch: ' + name)
    task=task_config(task)
    snapshot=origin_snapshot if original==retrieve_run else (verified[0] if verified is not None else upstream(project,retrieve_run)[0])
    if task != result['task']: return {'status':'not_applicable','reason':'task_changed','run':run}
    if snapshot['input_identity']!=result['input']['input_identity']: return {'status':'not_applicable','reason':'input_changed','run':run}
    if not historical and information.verification_context(project, evidence, run=retrieve_run) != result.get('verification', {}):
        return {'status':'not_applicable','reason':'verification_changed','run':run}
    if not historical and increments.context(project, retrieve_run, evidence) != result.get('increments', {}):
        return {'status':'not_applicable','reason':'increments_changed','run':run}
    return {'status': status, 'run': run, 'retrieve_run': original, 'requested_retrieve_run':retrieve_run,'requested_web_captures':snapshot['web_captures'],'output': str(folder)}


def compile_file(project, run, path):
    """Compile a reviewed standalone host draft against the frozen upstream."""
    final, work = run_paths(project, run, 'synthesize')
    require(work.is_dir() and not final.exists(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(request['input'] == snapshot, 'upstream changed since prepare')
    obj = decode(read_bytes(Path(path)))
    fields(obj, ('draft','review','references'), label='reviewed draft')
    candidate, markdown = compile_draft(obj['draft'], evidence, request['task'], obj['review'])
    candidate['references'] = obj['references']
    validate_candidate(candidate, parse_document(markdown, zh=request['task']['language'].lower().startswith('zh')),
                       evidence, request['task'])
    write_json(work / 'candidate.json', candidate, overwrite=True)
    atomic(work / 'candidate.md', markdown.encode('utf-8'))
    return {'status':'prepared','work':str(work)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('prepare','compile','finish','reuse'):
        p = sub.add_parser(name)
        p.add_argument('--project', required=True)
        p.add_argument('--run', required=True)
        if name == 'compile':
            p.add_argument('--draft', required=True)
        elif name != 'finish':
            p.add_argument('--retrieve-run', required=True)
            p.add_argument('--task', required=True)
    args = parser.parse_args()
    def operation():
        if args.command == 'finish':
            return finish(args.project,args.run)
        if args.command == 'compile':
            return compile_file(args.project,args.run,args.draft)
        operation = prepare if args.command == 'prepare' else reuse
        return operation(args.project,args.retrieve_run,args.run,decode(read_bytes(Path(args.task))))
    return cli_result(operation)


if __name__ == '__main__':
    sys.exit(main())
, left, re.I):
        direction = 'down'
    elif re.search(r'(?:增长|上升|上涨|增加|扩大|提高)' + qualifier + r'



# The model supplies each substantive claim once; numbering and citations are derived.
def draft_text(value, label):
    require(nonempty(value) and '\n' not in value and '\r' not in value and
            not re.search(r'<!--|-->|[\[\]<>|]|^#', value), 'invalid plain text: ' + label)
    return value.strip()


def render_claims(claims, evidence, zh, *, add_unit=None):
    parts = []
    for claim in sequence(claims, 'claims'):
        fields(claim, ('text','evidence_ids') if add_unit is None else ('text','evidence_ids','relation'),
               () if add_unit is None else ('note',), label='claim')
        statement = draft_text(claim['text'], 'claim')
        text = statement.rstrip('。！？；;!?.，,：:').rstrip()
        require(substantive(text), 'empty claim')
        refs = ids(claim['evidence_ids'], EID, 'claim')
        require(refs <= evidence.keys(), 'unknown claim evidence')
        marker = add_unit(claim, statement) if add_unit is not None else ''
        parts.append(text + ''.join('[' + eid + ']' for eid in claim['evidence_ids']) + marker)
    if not parts:
        return ''
    return ('；' if zh else '; ').join(parts) + ('。' if zh else '.')


def compile_block(block, evidence, zh, units, notes, *, unit_offset=0, note_offset=0):
    """Create a single mapped block; each claim is used exactly once."""
    kind = block.get('kind') if isinstance(block, dict) else None
    def add_unit(claim, text):
        uid = f'S{unit_offset + len(units)+1:03}'
        units.append(dict(id=uid, statement=text, evidence_ids=claim['evidence_ids'],
                          relation=draft_text(claim['relation'], 'relation')))
        if 'note' not in claim:
            return ''
        nid = f'N{note_offset + len(notes)+1:03}'
        notes.append(dict(id=nid, text=draft_text(claim['note'], 'note')))
        return '[!' + nid + ']'

    def render(claims):
        value = render_claims(claims, evidence, zh, add_unit=add_unit)
        require(bool(value), 'body block needs a claim')
        return value

    if kind == 'paragraph':
        fields(block, ('kind','claims'), label='paragraph')
        return render(block['claims'])
    if kind in {'ul','ol'}:
        fields(block, ('kind','items'), label='list')
        return '\n'.join(('- ' if kind == 'ul' else f'{i}. ') + render(item)
                         for i,item in enumerate(sequence(block['items'],'items'),1))
    if kind == 'table':
        fields(block, ('kind','headers','rows'), label='table')
        headers = [draft_text(v,'table header') for v in sequence(block['headers'],'headers')]
        require(bool(headers), 'table needs headers')
        rows = [headers, ['---']*len(headers)]
        for row in sequence(block['rows'],'rows'):
            require(isinstance(row,list) and len(row)==len(headers), 'table column count mismatch')
            rows.append([draft_text(cell,'table label') if isinstance(cell,str) else render(cell)
                         for cell in row])
        return '\n'.join('| ' + ' | '.join(row) + ' |' for row in rows)
    raise ValueError('invalid draft block kind')


def compile_draft(draft, evidence, task, review):
    fields(draft, ('title','blocks','abstract','important_evidence','omissions','limitations'), label='draft')
    zh = task['language'].lower().startswith('zh')
    title = draft_text(draft['title'],'title')
    lines, units, paragraphs, notes = ['# ' + title], [], [], []
    counts = [0,0,0]
    for block in sequence(draft['blocks'],'blocks'):
        if isinstance(block,dict) and block.get('kind') == 'heading':
            fields(block, ('kind','level','title'), label='heading')
            level = block['level']
            require(type(level) is int and 2<=level<=4, 'invalid heading level')
            text = draft_text(block['title'],'heading')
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
    used = {}
    for unit in units:
        for eid in unit['evidence_ids']:
            used[eid] = max(used.get(eid,0),len(unit['evidence_ids']))
    important = set(strings(draft['important_evidence'],'important evidence',allow_empty=True))
    require(important <= evidence.keys(), 'unknown important evidence')
    omissions = draft['omissions']
    require(isinstance(omissions,dict) and set(omissions)==set(evidence)-set(used) and
            all(nonempty(v) for v in omissions.values()), 'omissions must explain every unused evidence ID')
    dispositions = {eid: dict(status='merged' if used[eid]>1 else 'included',important=eid in important)
                    if eid in used else dict(status='omitted',important=eid in important,reason=omissions[eid])
                    for eid in evidence}
    abstract = render_claims(draft['abstract'], evidence, zh)
    candidate = dict(abstract=abstract,units=units,paragraphs=paragraphs,notes=notes,
                     dispositions=dispositions,limitations=draft['limitations'],review=review,references=[])
    return candidate, '\n\n'.join(lines)+'\n'


def validate_candidate(candidate, document, evidence, task):
    fields(candidate, ('units','dispositions','paragraphs','review','limitations','references','notes','abstract'), label='candidate')
    units = {}
    reverse = {eid: set() for eid in evidence}
    for u in sequence(candidate['units'], 'units'):
        fields(u, ('id','statement','evidence_ids','relation'), label='unit')
        uid = u['id']
        require(isinstance(uid, str) and re.fullmatch(r'S[0-9]{3,}', uid) and uid not in units, 'invalid/duplicate unit ID')
        require(nonempty(u['statement']) and nonempty(u['relation']), 'missing unit statement/relation')
        refs = ids(u['evidence_ids'], EID, uid)
        require(refs <= evidence.keys(), 'unknown evidence in ' + uid)
        units[uid] = refs
        for eid in refs:
            reverse[eid].add(uid)
    dispositions = candidate['dispositions']
    require(isinstance(dispositions, dict) and dispositions.keys() == evidence.keys(), 'dispositions must cover exactly all input evidence')
    for eid, d in dispositions.items():
        fields(d, ('status','important'), ('reason',), 'disposition ' + eid)
        require(type(d['important']) is bool, 'importance must be boolean: ' + eid)
        refs = reverse[eid]
        if d['status'] == 'omitted':
            require(not refs and nonempty(d.get('reason')), 'omitted evidence needs reason and no unit: ' + eid)
        else:
            require(d['status'] in {'included','merged'} and refs and 'reason' not in d, 'invalid inclusion disposition: ' + eid)
            if d['status'] == 'merged':
                require(any(len(units[uid]) > 1 for uid in refs), 'merged evidence needs a multi-evidence unit: ' + eid)
    blocks = document['blocks']
    used_units = set()
    seen = set()
    for p in sequence(candidate['paragraphs'], 'paragraphs'):
        fields(p, ('id','unit_ids'), label='paragraph')
        pid = p['id']
        require(isinstance(pid, str) and pid in blocks and pid not in seen, 'unknown/duplicate paragraph')
        refs = ids(p['unit_ids'], r'S[0-9]{3,}', pid)
        require(refs <= units.keys(), 'unknown unit in ' + pid)
        text = '\n'.join(block_lines(blocks[pid]))
        reject_manual_citations(CITE.sub('', text), pid)
        groups=block_claim_groups(blocks[pid],pid)
        require(len(groups)==len(p['unit_ids']), 'one citation cluster required per claim unit: '+pid
                + f" ({len(groups)} clusters, {len(p['unit_ids'])} units)")
        for uid,cited in zip(p['unit_ids'],groups):
            require(set(cited)==units[uid], 'citation cluster/claim mismatch: '+pid)
            check_claim_group(cited,evidence,pid)
        # Catch malformed bracket-style references as well as valid-looking unknown IDs.
        require(not re.search(r'\[\^?E[0-9A-Fa-f][^\]\n]*\]', CITE.sub('', text)), 'malformed evidence citation: ' + pid)
        seen.add(pid)
        used_units.update(refs)
    require(seen == blocks.keys() and used_units == units.keys(), 'unmapped paragraph or unused unit')
    require(list(blocks) == [p['id'] for p in candidate['paragraphs']], 'paragraph order mismatch')
    # A no-evidence/no-inclusion result is explicit, not a fabricated factual paragraph.
    review = candidate['review']
    validate_review(review)
    strings(candidate['limitations'], 'limitations', allow_empty=True)
    included = {eid for eid, d in dispositions.items() if d['status'] != 'omitted'}
    try:
        validate_abstract(candidate['abstract'], included, evidence)
    except ValueError as exc:
        raise InvalidAbstract(str(exc)) from exc
    important={eid for eid,d in dispositions.items() if d['important']}
    require(not important or bool(important & included), 'all important evidence omitted; revise task scope or candidate')
    tree = document['tree']
    validate_publication(candidate, document['text'], evidence, included)
    metric = 'han_characters' if task['language'].lower().startswith('zh') else 'words'
    count = count_length('\n'.join(line for b in blocks.values() for line in block_lines(b)), metric)
    omitted = {eid for eid, d in dispositions.items() if d['status'] == 'omitted'}
    return {'body_length': {'metric': metric, 'count': count}, 'evidence_count': len(evidence),
            'disposition_count': len(dispositions), 'disposition_coverage': 1.0 if evidence else None,
            'important_count': len(important), 'important_included_count': len(important - omitted),
            'important_inclusion_rate': len(important - omitted) / len(important) if important else None,
            'omitted_count': len(omitted), 'paragraph_count': len(blocks), 'unit_count': len(units),
            'abstract_length': {'metric': metric, 'count': count_length(candidate['abstract'],metric)},
            'logic_node_count': len(tree)}


def validate_publication(candidate, markdown, evidence, included):
    mapped = set()
    identities = set()
    urls=set()
    for r in sequence(candidate['references'], 'references'):
        fields(r, ('author','date','title','provenance','evidence_ids'), ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'), 'reference')
        for key in ('author','date','title'):
            require(r[key] is None or nonempty(r[key]), 'invalid reference ' + key)
        for key in ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'):
            require(key not in r or nonempty(r[key]), 'invalid optional reference ' + key)
        require(not any(re.search(r'\[!N|\[E[0-9a-f]{24}\]|\*\*', v) for k, v in r.items() if isinstance(v, str) and k not in {'url','provenance'}), 'reserved inline marker in bibliography metadata')
        require(nonempty(r['provenance']), 'reference metadata provenance required')
        require(r['title'] or r.get('description'), 'missing title requires factual bracketed description')
        require(not r.get('short_author') or r['author'], 'short author requires known author')
        kind = r.get('type', 'report')
        require(kind in {'report','book','journal_article','chapter','webpage'}, 'unsupported reference type')
        allowed = {'report':{'edition'},'book':{'edition'},'journal_article':{'container','volume','issue','pages'},'chapter':{'container','editors','pages','edition'},'webpage':set()}[kind]
        require(set(r) & {'container','volume','issue','pages','editors','edition'} <= allowed, 'metadata fields incompatible with reference type')
        if kind in {'journal_article','chapter'}:
            require(nonempty(r.get('container')), 'container title required for journal/chapter')
        if kind == 'chapter':
            require(nonempty(r.get('editors')), 'chapter editor(s) required')
        d = r['date']
        if d:
            require(re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', d), 'invalid publication date')
            date.fromisoformat(d + ('-01-01' if len(d)==4 else '-01' if len(d)==7 else ''))
        if r.get('url'):
            u = urlsplit(r['url'])
            require(u.scheme in {'http','https'} and u.netloc and not u.username and not u.password and not any(c.isspace() for c in r['url']), 'unsafe bibliography URL')
            url_id=u._replace(fragment='').geturl()
            require(url_id not in urls, 'duplicate bibliography URL; merge evidence IDs')
            urls.add(url_id)
        refs = ids(r['evidence_ids'], EID, 'reference evidence')
        require(refs <= included and not refs & mapped, 'reference evidence must map once to an included evidence ID')
        mapped.update(refs)
        for eid in refs:
            known = evidence[eid].get('publication_date')
            if known and re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', known):
                require(d and (d.startswith(known) or known.startswith(d)), 'reference date conflicts with evidence: ' + eid)
        normalized=lambda v: re.sub(r'\s+','',v or '').strip('《》').casefold()
        ident = (normalized(r.get('author')),normalized(r.get('title') or r.get('description')),r.get('date'),normalized(r.get('container')),r.get('volume'),r.get('issue'),r.get('pages'),r.get('edition'))
        require(ident not in identities, 'duplicate bibliography work; merge evidence IDs')
        identities.add(ident)
    require(mapped == included, 'bibliography must cover all and only included evidence')
    notes = {}
    for n in sequence(candidate['notes'], 'notes'):
        fields(n, ('id','text'), label='note')
        require(isinstance(n['id'], str) and re.fullmatch(r'N[0-9]{3,}', n['id']) and n['id'] not in notes and nonempty(n['text']), 'invalid note')
        require(not CITE.search(n['text']) and not NOTE.search(n['text']), 'notes cannot hide unmapped evidence or nest notes')
        notes[n['id']] = n['text']
    markers = NOTE.findall(markdown)
    require(len(markers) == len(set(markers)) and set(markers) == notes.keys(), 'note markers must match notes one-to-one')
    require('[!N' not in NOTE.sub('', markdown), 'malformed note marker')
    # Candidate is plain Markdown; generated links are exclusively owned by the renderer.
    require(not re.search(r'\]\s*\(|\[\^|<[^\n]*>', MARKER.sub('', markdown)), 'candidate links, footnotes or HTML are not allowed')


def render_publication(candidate, document, evidence, task, snapshot):
    """Render reference-level links from evidence IDs; preserve the evidence chain in JSON."""
    zh = task['language'].lower().startswith('zh')
    refs = sorted(candidate['references'], key=lambda r: ((r['author'] or r['title'] or r.get('description','')).casefold(), r['date'] or '', (r['title'] or r.get('description','')).casefold()))
    by_eid = {}
    groups = {}
    for r in refs:
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        groups.setdefault(key, []).append(r)
    def suffix(i):
        out = ''
        while i >= 0:
            out = chr(97+i%26)+out
            i = i//26-1
        return out
    published = []
    positions={id(r):i for group in groups.values() for i,r in enumerate(group)}
    for i, r in enumerate(refs, 1):
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        siblings = groups[key]
        year = key[1] + (('-' if key[1]=='n.d.' else '') + suffix(positions[id(r)]) if len(siblings)>1 else '')
        item = {**r, 'number':i, 'anchor':f'ref-{i}', 'citation_year':year, 'citation_author':r.get('short_author') or key[0]}
        published.append(item)
        for eid in r['evidence_ids']:
            by_eid[eid] = item
    notes = {n['id']: n['text'] for n in candidate['notes']}
    note_order = NOTE.findall(document['text'])
    notices = list(candidate['limitations'])
    if snapshot['retrieval_status']=='blocked':
        notices.insert(0, '上游检索未完成，本文仅为部分材料。' if zh else 'Upstream retrieval is blocked; this is a partial synthesis.')
        notices.extend(snapshot['issues']+snapshot['report_issues'])
    elif snapshot['retrieval_status']=='provisional':
        notices.append('上游检索复查为暂定结果，未进行独立复查。' if zh else 'Upstream review is provisional, not independent.')
    if candidate['review']['method'] == 'same_context':
        notices.append('综合复查在同一上下文完成，尚未独立复查。' if zh else 'Synthesis was reviewed in the same context, not independently.')
    if not candidate['units']:
        notices.append('未纳入有效证据，不能据此断言相关事实不存在。' if zh else 'No evidence included; this does not establish absence of facts.')
    notices.append('依据检索快照综合，来源主张未经独立事实核查。' if zh else 'Based on the retrieval snapshot; source claims not independently fact-checked.')
    for eid, d in candidate['dispositions'].items():
        if d['status']=='omitted' and d['important']:
            notices.append(('未纳入重要证据 ' if zh else 'Important omitted evidence ') + eid + ': ' + d['reason'])
    general = ' '.join(dict.fromkeys(notices))
    note_order = ['general'] + note_order
    notes['general'] = general
    note_num = {n:i for i,n in enumerate(note_order,1)}
    def esc(s): return html.escape(str(s), quote=True)
    def note_link(n):
        i = note_num[n]
        label = ('注' if zh else 'n') + str(i)
        return f'<sup><a id="note-back-{i}" href="#note-{i}" title="Note {i}">[{label}]</a></sup>'
    citation_groups = []
    claim_ids={p['id']:p['unit_ids'] for p in candidate['paragraphs']}
    claim_cursor=iter(())
    # One generated token per citation cluster; multiple works refer to the SAME claim.
    def citation(match):
        eids = list(dict.fromkeys(CITE.findall(match.group())))
        rows = sorted({by_eid[e]['number']:by_eid[e] for e in eids}.values(),key=lambda r:r['number'])
        j = len(citation_groups)+1
        citation_groups.append({'id':f'C{j:03}', 'paragraph_id':current, 'unit_id':next(claim_cursor), 'evidence_ids':eids,'reference_numbers':[r['number'] for r in rows]})
        if len(rows)==1:
            r=rows[0]
            return f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">（{esc(r["citation_author"])}, {esc(r["citation_year"])}）</a>' if zh else f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">({esc(r["citation_author"])}, {esc(r["citation_year"])})</a>'
        names = {r['citation_author'] for r in rows}
        name = by_eid[eids[0]]['citation_author'] + (('等' if zh else ' et al.') if len(names)>1 else '')
        nums = ', '.join(f'<a href="#{r["anchor"]}">{r["number"]}</a>' for r in rows)
        label = f'（{esc(name)}）' if zh else f'({esc(name)})'
        return f'<span class="citation" id="cite-{j}">{label}<sup>[{nums}]</sup></span>'
    current = None
    tree = document['tree']
    md_lines, html_lines = [], []
    def inline(line):
        # Interpret only original input tokens; never reprocess generated HTML.
        parts, end = [], 0
        for match in INLINE.finditer(line):
            parts.append(esc(line[end:match.start()]))
            if match[1]:
                parts.append(note_link(match[1]))
            elif match[2]:
                parts.append('<strong>' + inline(match[2]) + '</strong>')
            else:
                parts.append(citation(match))
            end = match.end()
        parts.append(esc(line[end:]))
        return ''.join(parts)

    for kind, value in document['order']:
        if kind == 'heading':
            current = None
            level, content = value['level'], esc(value['title'])
            if level == 1:
                content += note_link('general')
            anchor = '<a id="'+value['id']+'"></a>'
            md_lines.extend([anchor, '', '#'*level+' '+content, ''])
            html_lines.append(anchor+f'<h{level}>{content}</h{level}>')
            if level == 1:
                # Abstract's validated evidence IDs remain in candidate/JSON only.
                abstract_title = '摘要' if zh else 'Abstract'
                abstract = CITE.sub('', candidate['abstract']) or ('本次未纳入有效证据，无法形成实质性综合摘要。' if zh else 'No evidence was included; a substantive abstract cannot be produced.')
                abstract_html = esc(abstract)
                md_lines.extend(['---', '', '**'+abstract_title+'**', '', ('\u3000\u3000' if zh else '')+abstract_html, '', '---', ''])
                html_lines.append('<section class="abstract"><h2>'+abstract_title+'</h2><p>'+abstract_html+'</p></section>')
                diagram_md, diagram_html = render_logic_tree(tree, zh)
                md_lines.extend(diagram_md + ['', '---', ''])
                html_lines.append(diagram_html)
            continue
        current = value
        claim_cursor=iter(claim_ids[current])
        block = document['blocks'][current]
        # Parse once, render each citation once, share rendered cells/items across formats.
        md_lines.append(f'<!-- {current} -->')
        if block['kind'] == 'table':
            rows = [[inline(cell) for cell in row] for row in block['rows']]
            def cells(row, tag):
                return '<tr>'+''.join(f'<{tag}>{v}</{tag}>' for v in row)+'</tr>'
            html_lines.append('<table><thead>'+cells(rows[0],'th')+'</thead><tbody>'+''.join(cells(row,'td') for row in rows[2:])+'</tbody></table>')
            lines = ['| ' + ' | '.join(row) + ' |' for row in rows]
        elif block['kind'] in {'ol', 'ul'}:
            tag = block['kind']
            items = [(mark, inline(text)) for mark, text in block['items']]
            html_lines.append(f'<{tag}>'+''.join('<li>'+text+'</li>' for _,text in items)+f'</{tag}>')
            lines = [mark + ' ' + text for mark,text in items]
        else:
            lines = [inline(line) for line in block['lines']]
            lines[0] = lines[0].lstrip(' \t\u3000') if zh else lines[0]
            html_lines.append('<p class="body-paragraph">'+'<br>'.join(lines)+'</p>')
            if zh:
                lines[0] = '\u3000\u3000' + lines[0]
        md_lines.extend(lines + [''])
    note_heading='附注' if zh else 'Notes'
    ref_heading='参考文献' if zh else 'References'
    md_lines.extend(['','## '+note_heading,''])
    html_lines.append(f'<section class="notes"><h2>{note_heading}</h2>')
    for n in note_order:
        i=note_num[n]
        label = ('注' if zh else 'n') + str(i)
        line=f'<p id="note-{i}"><sup>[{label}]</sup> {esc(notes[n])} <a href="#note-back-{i}" aria-label="Back">↩</a></p>'
        md_lines.append(line); html_lines.append(line)
    html_lines.append('</section>')
    md_lines.extend(['','## '+ref_heading,''])
    html_lines.append(f'<section class="references"><h2>{ref_heading}</h2>')
    for r in published:
        # APA-style report entries, known fields only. Missing title uses bracket description, not a fabricated title.
        kind = r.get('type','report')
        title = (esc(r['title']) if kind in {'journal_article','chapter'} else f'<i>{esc(r["title"])}</i>') if r['title'] else f'[{esc(r["description"])}]'
        if r.get('edition') and kind != 'chapter': title+=' ('+esc(r['edition'])+')'
        d=r['date']; year=r['citation_year']
        when=year
        if d and len(d)>4 and kind in {'report','webpage'}:
            dt=date.fromisoformat(d+('-01' if len(d)==7 else ''))
            when=year+', '+dt.strftime('%B')+(f' {dt.day}' if len(d)==10 else '')
        if r['author']: entry=f'{esc(r["author"])}. ({esc(when)}). {title}.'
        else: entry=f'{title}. ({esc(when)}).'
        if kind == 'journal_article':
            entry+=' <i>'+esc(r['container'])+'</i>'
            if r.get('volume'): entry+=', <i>'+esc(r['volume'])+'</i>'
            if r.get('issue'): entry+='('+esc(r['issue'])+')'
            if r.get('pages'): entry+=', '+esc(r['pages'])
            entry+='.'
        elif kind == 'chapter':
            entry+=' In '+esc(r['editors'])+', <i>'+esc(r['container'])+'</i>'
            extras=([r['edition']] if r.get('edition') else [])+(['pp. '+r['pages']] if r.get('pages') else [])
            if extras: entry+=' ('+esc(', '.join(extras))+')'
            entry+='.'
        if kind!='journal_article' and r.get('publisher') and r['publisher']!=r['author']: entry+=' '+esc(r['publisher'])+'.'
        if r.get('url'): entry+=f' <a href="{esc(r["url"])}">{esc(r["url"])}</a>'
        line=f'<p id="{r["anchor"]}" class="reference"><span class="refnum">[{r["number"]}]</span> {entry}</p>'
        md_lines.append(line); html_lines.append(line)
        # Provenance and exact quote/location remain available without cluttering the reference line.
        detail='<details><summary>'+('来源定位与原始证据' if zh else 'Source locations and evidence')+'</summary><p>'+esc(r['provenance'])+'</p><ul>'
        for eid in r['evidence_ids']:
            e=evidence[eid]; detail+=f'<li><code>{esc(eid)}</code> · {esc(e["source"])} · {esc(e["location"])}<br>{esc(e["quote"])}</li>'
        detail+='</ul></details>'
        html_lines.append(detail)
    if not published:
        line='本次无引用文献。' if zh else 'No references cited.'
        md_lines.append(line); html_lines.append('<p>'+line+'</p>')
    html_lines.append('</section>')
    css='''body{font:17px/1.85 system-ui,"Noto Sans CJK SC",sans-serif;color:#20252b;max-width:850px;margin:48px auto;padding:0 24px}h1{font-size:1.9em;line-height:1.4}h2{font-size:1.3em;margin-top:1.8em}h3{font-size:1.13em;margin-top:1.45em}h4{font-size:1.02em;margin-top:1.2em}h2,h3,h4{line-height:1.5;margin-bottom:.65em}p{margin:0 0 1.1em}html:lang(zh) p.body-paragraph{text-indent:2em}a{color:#245d88;text-decoration:none}a:hover{text-decoration:underline}sup{font-size:.72em}section.notes,section.references{border-top:1px solid #d4d9df;margin-top:2em;font-size:.88em}.reference{padding-left:2em;text-indent:-2em;overflow-wrap:anywhere}.refnum{color:#66717d}details{font-size:.85em;color:#52606b;margin:-.7em 0 1.2em 2em}summary{cursor:pointer}li{overflow-wrap:anywhere}:target{background:#fff1bf;scroll-margin-top:20px}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:6px} @media print{body{margin:0;max-width:none}details{display:none}}'''
    css += ' .abstract{padding:1em 0 1.2em;border-top:1px solid #d4d9df;margin:1.5em 0 0}.abstract h2{font-size:1.05em;margin:0 0 .55em}.abstract p{margin:0}html:lang(zh) .abstract p{text-indent:2em}.logic-map{margin:0 0 2em;padding:1.2em 0;border-block:1px solid #d4d9df}.logic-map h2{margin:0 0 .3em}.logic-caption{color:#52606b;font-size:.82em}.logic-tree{font-size:.89em;line-height:1.55}.logic-root,.logic-node{border:1px solid #c4ced9;background:white;border-radius:6px;padding:.65em .8em;overflow-wrap:anywhere}.logic-root{background:#e5edf6;border-color:#97b0c8;font-weight:650;text-align:center}.logic-tree a{color:#223b54;display:block}.logic-tree ul{list-style:none;margin:0;padding:0 0 0 1.15em}.logic-tree li{position:relative;padding:.65em 0 0 1em;border-left:1.5px solid #95a9bd}.logic-tree li::before{content:"";position:absolute;left:0;top:1.65em;width:1em;border-top:1.5px solid #95a9bd}.logic-tree li:last-child{border-left:0}.logic-tree li:last-child::after{content:"";position:absolute;left:0;top:0;height:1.65em;border-left:1.5px solid #95a9bd}.logic-tree>ul>li>.logic-node{background:#edf2f7;font-weight:600}.logic-tree>ul>li>ul>li>.logic-node{font-weight:500}.logic-tree>ul>li>ul>li>ul>li>.logic-node{font-size:.94em}.logic-node:hover,.logic-root:hover{border-color:#245d88}.logic-tree li{overflow-wrap:break-word} @media print{.logic-node,.logic-root{break-inside:avoid}}'
    page=f'<!doctype html><html lang="{esc(task["language"])}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(task["objective"])}</title><style>{css}</style></head><body>'+ '\n'.join(html_lines)+'</body></html>\n'
    return '\n'.join(md_lines)+'\n', page, {'references':published,'citation_groups':citation_groups,'notes':[{'number':note_num[n],'id':n,'text':notes[n]} for n in note_order], 'logic_tree':tree}


def finish(project, run):
    final, work = run_paths(project, run, 'synthesize')
    require(not final.exists() and work.is_dir(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    require(request.get('schema_version') == SCHEMA and request.get('skill_version') == VERSION and request.get('run') == run, 'unsupported/mismatched prepared run')
    task = task_config(request['task'])
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(snapshot == request['input'], 'upstream changed since prepare; create new run')
    information.validate_context(request.get('verification', {}), evidence)
    if request.get('increments') and request['increments'] != increments.context(project, request['input']['retrieve_run'], evidence):
        raise ValueError('frozen increment context changed')
    candidate = decode(read_bytes(work / 'candidate.json'))
    markdown = read_bytes(work / 'candidate.md').decode('utf-8')
    document = parse_document(markdown, zh=task['language'].lower().startswith('zh'))
    stats = validate_candidate(candidate, document, evidence, task)
    synthesis_status = 'passed' if candidate['review']['method'] == 'independent_context' else 'provisional'
    status = min((snapshot['retrieval_status'], synthesis_status), key=('blocked', 'provisional', 'passed').index)
    md, page, publication = render_publication(candidate, document, evidence, task, snapshot)
    output = md.encode('utf-8')
    page = page.encode('utf-8')
    result = {**request, **{k: candidate[k] for k in ('abstract','units','dispositions','paragraphs','review','limitations')},
              'publication': publication, 'audit': {'status': status, 'synthesis_status': synthesis_status,
              'structural_status': 'passed', 'semantic_review': 'host_reported', 'source_truth': 'unverified',
              **stats, 'markdown_hash': digest(output), 'html_hash': digest(page)}}
    # Single writer. Publish all three files together by renaming a new directory on the same filesystem.
    with tempfile.TemporaryDirectory(prefix='.publish-', dir=final.parent) as tmp:
        publish = Path(tmp) / 'result'
        publish.mkdir()
        (publish / 'synthesis.md').write_bytes(output)
        (publish / 'synthesis.html').write_bytes(page)
        write_json(publish / 'synthesis.json', sealed(result))
        require(not final.exists(), 'output already exists')
        publish.rename(final)
    # Keep non-final working records only on failure. Never delete arbitrary user files.
    cleanup_errors = []
    for name in ('request.json','candidate.json','candidate.md'):
        try:
            (work / name).unlink()
        except OSError as exc:
            cleanup_errors.append(str(exc))
    try:
        work.rmdir()
    except OSError as exc:
        cleanup_errors.append(str(exc))
    return {'status': status, 'output': str(final), **result['audit'], 'cleanup_warnings': cleanup_errors}


def reuse(project, retrieve_run, run, task):
    """Check one existing publication against the requested snapshot; never write or relabel it."""
    return _reuse(project, retrieve_run, run, task)


def _reuse(project, retrieve_run, run, task, *, verified=None, historical=False):
    folder, _ = run_paths(project, run, 'synthesize')
    result = unseal(decode(read_bytes(folder / 'synthesis.json')))
    require(result.get('schema_version') == SCHEMA and result.get('skill_version') == VERSION and result.get('run') == run, 'unsupported/mismatched published run')
    require({p.name for p in folder.iterdir()}=={'synthesis.json','synthesis.md','synthesis.html'}, 'unexpected/missing publication files')
    for entry in folder.iterdir(): require(safe_path(entry).is_file(), 'invalid publication file')
    original = result['input']['retrieve_run']
    origin_snapshot,evidence = verified if verified is not None and original == retrieve_run else upstream(project,original)
    require(origin_snapshot==result['input'], 'original upstream changed')
    fields(result, ('schema_version','skill_version','run','input','task','abstract','units','dispositions','paragraphs','review','limitations','publication','audit'), ('verification','increments'), label='publication')
    information.validate_context(result.get('verification', {}), evidence)
    if result.get('increments') and result['increments'] != increments.context(project, original, evidence):
        raise ValueError('frozen increment context changed')
    require(isinstance(result['dispositions'],dict) and set(result['dispositions'])==set(evidence), 'published disposition coverage mismatch')
    audit = result['audit']
    validate_review(result['review'])
    review = result['review']['method']
    stage = 'passed' if review == 'independent_context' else 'provisional'
    status = min((origin_snapshot['retrieval_status'], stage), key=('blocked','provisional','passed').index)
    require(audit.get('status') == status and audit.get('synthesis_status') == stage and audit.get('structural_status') == 'passed' and audit.get('source_truth') == 'unverified', 'invalid published audit')
    for name, field in (('synthesis.md','markdown_hash'), ('synthesis.html','html_hash')):
        require(digest(read_bytes(folder / name)) == audit[field], 'published output hash mismatch: ' + name)
    task=task_config(task)
    snapshot=origin_snapshot if original==retrieve_run else (verified[0] if verified is not None else upstream(project,retrieve_run)[0])
    if task != result['task']: return {'status':'not_applicable','reason':'task_changed','run':run}
    if snapshot['input_identity']!=result['input']['input_identity']: return {'status':'not_applicable','reason':'input_changed','run':run}
    if not historical and information.verification_context(project, evidence, run=retrieve_run) != result.get('verification', {}):
        return {'status':'not_applicable','reason':'verification_changed','run':run}
    if not historical and increments.context(project, retrieve_run, evidence) != result.get('increments', {}):
        return {'status':'not_applicable','reason':'increments_changed','run':run}
    return {'status': status, 'run': run, 'retrieve_run': original, 'requested_retrieve_run':retrieve_run,'requested_web_captures':snapshot['web_captures'],'output': str(folder)}


def compile_file(project, run, path):
    """Compile a reviewed standalone host draft against the frozen upstream."""
    final, work = run_paths(project, run, 'synthesize')
    require(work.is_dir() and not final.exists(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(request['input'] == snapshot, 'upstream changed since prepare')
    obj = decode(read_bytes(Path(path)))
    fields(obj, ('draft','review','references'), label='reviewed draft')
    candidate, markdown = compile_draft(obj['draft'], evidence, request['task'], obj['review'])
    candidate['references'] = obj['references']
    validate_candidate(candidate, parse_document(markdown, zh=request['task']['language'].lower().startswith('zh')),
                       evidence, request['task'])
    write_json(work / 'candidate.json', candidate, overwrite=True)
    atomic(work / 'candidate.md', markdown.encode('utf-8'))
    return {'status':'prepared','work':str(work)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('prepare','compile','finish','reuse'):
        p = sub.add_parser(name)
        p.add_argument('--project', required=True)
        p.add_argument('--run', required=True)
        if name == 'compile':
            p.add_argument('--draft', required=True)
        elif name != 'finish':
            p.add_argument('--retrieve-run', required=True)
            p.add_argument('--task', required=True)
    args = parser.parse_args()
    def operation():
        if args.command == 'finish':
            return finish(args.project,args.run)
        if args.command == 'compile':
            return compile_file(args.project,args.run,args.draft)
        operation = prepare if args.command == 'prepare' else reuse
        return operation(args.project,args.retrieve_run,args.run,decode(read_bytes(Path(args.task))))
    return cli_result(operation)


if __name__ == '__main__':
    sys.exit(main())
, left) or re.search(r'\b(?:increased|grew|rose|expanded|climbed|increase|growth)' + english + r'



# The model supplies each substantive claim once; numbering and citations are derived.
def draft_text(value, label):
    require(nonempty(value) and '\n' not in value and '\r' not in value and
            not re.search(r'<!--|-->|[\[\]<>|]|^#', value), 'invalid plain text: ' + label)
    return value.strip()


def render_claims(claims, evidence, zh, *, add_unit=None):
    parts = []
    for claim in sequence(claims, 'claims'):
        fields(claim, ('text','evidence_ids') if add_unit is None else ('text','evidence_ids','relation'),
               () if add_unit is None else ('note',), label='claim')
        statement = draft_text(claim['text'], 'claim')
        text = statement.rstrip('。！？；;!?.，,：:').rstrip()
        require(substantive(text), 'empty claim')
        refs = ids(claim['evidence_ids'], EID, 'claim')
        require(refs <= evidence.keys(), 'unknown claim evidence')
        marker = add_unit(claim, statement) if add_unit is not None else ''
        parts.append(text + ''.join('[' + eid + ']' for eid in claim['evidence_ids']) + marker)
    if not parts:
        return ''
    return ('；' if zh else '; ').join(parts) + ('。' if zh else '.')


def compile_block(block, evidence, zh, units, notes, *, unit_offset=0, note_offset=0):
    """Create a single mapped block; each claim is used exactly once."""
    kind = block.get('kind') if isinstance(block, dict) else None
    def add_unit(claim, text):
        uid = f'S{unit_offset + len(units)+1:03}'
        units.append(dict(id=uid, statement=text, evidence_ids=claim['evidence_ids'],
                          relation=draft_text(claim['relation'], 'relation')))
        if 'note' not in claim:
            return ''
        nid = f'N{note_offset + len(notes)+1:03}'
        notes.append(dict(id=nid, text=draft_text(claim['note'], 'note')))
        return '[!' + nid + ']'

    def render(claims):
        value = render_claims(claims, evidence, zh, add_unit=add_unit)
        require(bool(value), 'body block needs a claim')
        return value

    if kind == 'paragraph':
        fields(block, ('kind','claims'), label='paragraph')
        return render(block['claims'])
    if kind in {'ul','ol'}:
        fields(block, ('kind','items'), label='list')
        return '\n'.join(('- ' if kind == 'ul' else f'{i}. ') + render(item)
                         for i,item in enumerate(sequence(block['items'],'items'),1))
    if kind == 'table':
        fields(block, ('kind','headers','rows'), label='table')
        headers = [draft_text(v,'table header') for v in sequence(block['headers'],'headers')]
        require(bool(headers), 'table needs headers')
        rows = [headers, ['---']*len(headers)]
        for row in sequence(block['rows'],'rows'):
            require(isinstance(row,list) and len(row)==len(headers), 'table column count mismatch')
            rows.append([draft_text(cell,'table label') if isinstance(cell,str) else render(cell)
                         for cell in row])
        return '\n'.join('| ' + ' | '.join(row) + ' |' for row in rows)
    raise ValueError('invalid draft block kind')


def compile_draft(draft, evidence, task, review):
    fields(draft, ('title','blocks','abstract','important_evidence','omissions','limitations'), label='draft')
    zh = task['language'].lower().startswith('zh')
    title = draft_text(draft['title'],'title')
    lines, units, paragraphs, notes = ['# ' + title], [], [], []
    counts = [0,0,0]
    for block in sequence(draft['blocks'],'blocks'):
        if isinstance(block,dict) and block.get('kind') == 'heading':
            fields(block, ('kind','level','title'), label='heading')
            level = block['level']
            require(type(level) is int and 2<=level<=4, 'invalid heading level')
            text = draft_text(block['title'],'heading')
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
    used = {}
    for unit in units:
        for eid in unit['evidence_ids']:
            used[eid] = max(used.get(eid,0),len(unit['evidence_ids']))
    important = set(strings(draft['important_evidence'],'important evidence',allow_empty=True))
    require(important <= evidence.keys(), 'unknown important evidence')
    omissions = draft['omissions']
    require(isinstance(omissions,dict) and set(omissions)==set(evidence)-set(used) and
            all(nonempty(v) for v in omissions.values()), 'omissions must explain every unused evidence ID')
    dispositions = {eid: dict(status='merged' if used[eid]>1 else 'included',important=eid in important)
                    if eid in used else dict(status='omitted',important=eid in important,reason=omissions[eid])
                    for eid in evidence}
    abstract = render_claims(draft['abstract'], evidence, zh)
    candidate = dict(abstract=abstract,units=units,paragraphs=paragraphs,notes=notes,
                     dispositions=dispositions,limitations=draft['limitations'],review=review,references=[])
    return candidate, '\n\n'.join(lines)+'\n'


def validate_candidate(candidate, document, evidence, task):
    fields(candidate, ('units','dispositions','paragraphs','review','limitations','references','notes','abstract'), label='candidate')
    units = {}
    reverse = {eid: set() for eid in evidence}
    for u in sequence(candidate['units'], 'units'):
        fields(u, ('id','statement','evidence_ids','relation'), label='unit')
        uid = u['id']
        require(isinstance(uid, str) and re.fullmatch(r'S[0-9]{3,}', uid) and uid not in units, 'invalid/duplicate unit ID')
        require(nonempty(u['statement']) and nonempty(u['relation']), 'missing unit statement/relation')
        refs = ids(u['evidence_ids'], EID, uid)
        require(refs <= evidence.keys(), 'unknown evidence in ' + uid)
        units[uid] = refs
        for eid in refs:
            reverse[eid].add(uid)
    dispositions = candidate['dispositions']
    require(isinstance(dispositions, dict) and dispositions.keys() == evidence.keys(), 'dispositions must cover exactly all input evidence')
    for eid, d in dispositions.items():
        fields(d, ('status','important'), ('reason',), 'disposition ' + eid)
        require(type(d['important']) is bool, 'importance must be boolean: ' + eid)
        refs = reverse[eid]
        if d['status'] == 'omitted':
            require(not refs and nonempty(d.get('reason')), 'omitted evidence needs reason and no unit: ' + eid)
        else:
            require(d['status'] in {'included','merged'} and refs and 'reason' not in d, 'invalid inclusion disposition: ' + eid)
            if d['status'] == 'merged':
                require(any(len(units[uid]) > 1 for uid in refs), 'merged evidence needs a multi-evidence unit: ' + eid)
    blocks = document['blocks']
    used_units = set()
    seen = set()
    for p in sequence(candidate['paragraphs'], 'paragraphs'):
        fields(p, ('id','unit_ids'), label='paragraph')
        pid = p['id']
        require(isinstance(pid, str) and pid in blocks and pid not in seen, 'unknown/duplicate paragraph')
        refs = ids(p['unit_ids'], r'S[0-9]{3,}', pid)
        require(refs <= units.keys(), 'unknown unit in ' + pid)
        text = '\n'.join(block_lines(blocks[pid]))
        reject_manual_citations(CITE.sub('', text), pid)
        groups=block_claim_groups(blocks[pid],pid)
        require(len(groups)==len(p['unit_ids']), 'one citation cluster required per claim unit: '+pid
                + f" ({len(groups)} clusters, {len(p['unit_ids'])} units)")
        for uid,cited in zip(p['unit_ids'],groups):
            require(set(cited)==units[uid], 'citation cluster/claim mismatch: '+pid)
            check_claim_group(cited,evidence,pid)
        # Catch malformed bracket-style references as well as valid-looking unknown IDs.
        require(not re.search(r'\[\^?E[0-9A-Fa-f][^\]\n]*\]', CITE.sub('', text)), 'malformed evidence citation: ' + pid)
        seen.add(pid)
        used_units.update(refs)
    require(seen == blocks.keys() and used_units == units.keys(), 'unmapped paragraph or unused unit')
    require(list(blocks) == [p['id'] for p in candidate['paragraphs']], 'paragraph order mismatch')
    # A no-evidence/no-inclusion result is explicit, not a fabricated factual paragraph.
    review = candidate['review']
    validate_review(review)
    strings(candidate['limitations'], 'limitations', allow_empty=True)
    included = {eid for eid, d in dispositions.items() if d['status'] != 'omitted'}
    try:
        validate_abstract(candidate['abstract'], included, evidence)
    except ValueError as exc:
        raise InvalidAbstract(str(exc)) from exc
    important={eid for eid,d in dispositions.items() if d['important']}
    require(not important or bool(important & included), 'all important evidence omitted; revise task scope or candidate')
    tree = document['tree']
    validate_publication(candidate, document['text'], evidence, included)
    metric = 'han_characters' if task['language'].lower().startswith('zh') else 'words'
    count = count_length('\n'.join(line for b in blocks.values() for line in block_lines(b)), metric)
    omitted = {eid for eid, d in dispositions.items() if d['status'] == 'omitted'}
    return {'body_length': {'metric': metric, 'count': count}, 'evidence_count': len(evidence),
            'disposition_count': len(dispositions), 'disposition_coverage': 1.0 if evidence else None,
            'important_count': len(important), 'important_included_count': len(important - omitted),
            'important_inclusion_rate': len(important - omitted) / len(important) if important else None,
            'omitted_count': len(omitted), 'paragraph_count': len(blocks), 'unit_count': len(units),
            'abstract_length': {'metric': metric, 'count': count_length(candidate['abstract'],metric)},
            'logic_node_count': len(tree)}


def validate_publication(candidate, markdown, evidence, included):
    mapped = set()
    identities = set()
    urls=set()
    for r in sequence(candidate['references'], 'references'):
        fields(r, ('author','date','title','provenance','evidence_ids'), ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'), 'reference')
        for key in ('author','date','title'):
            require(r[key] is None or nonempty(r[key]), 'invalid reference ' + key)
        for key in ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'):
            require(key not in r or nonempty(r[key]), 'invalid optional reference ' + key)
        require(not any(re.search(r'\[!N|\[E[0-9a-f]{24}\]|\*\*', v) for k, v in r.items() if isinstance(v, str) and k not in {'url','provenance'}), 'reserved inline marker in bibliography metadata')
        require(nonempty(r['provenance']), 'reference metadata provenance required')
        require(r['title'] or r.get('description'), 'missing title requires factual bracketed description')
        require(not r.get('short_author') or r['author'], 'short author requires known author')
        kind = r.get('type', 'report')
        require(kind in {'report','book','journal_article','chapter','webpage'}, 'unsupported reference type')
        allowed = {'report':{'edition'},'book':{'edition'},'journal_article':{'container','volume','issue','pages'},'chapter':{'container','editors','pages','edition'},'webpage':set()}[kind]
        require(set(r) & {'container','volume','issue','pages','editors','edition'} <= allowed, 'metadata fields incompatible with reference type')
        if kind in {'journal_article','chapter'}:
            require(nonempty(r.get('container')), 'container title required for journal/chapter')
        if kind == 'chapter':
            require(nonempty(r.get('editors')), 'chapter editor(s) required')
        d = r['date']
        if d:
            require(re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', d), 'invalid publication date')
            date.fromisoformat(d + ('-01-01' if len(d)==4 else '-01' if len(d)==7 else ''))
        if r.get('url'):
            u = urlsplit(r['url'])
            require(u.scheme in {'http','https'} and u.netloc and not u.username and not u.password and not any(c.isspace() for c in r['url']), 'unsafe bibliography URL')
            url_id=u._replace(fragment='').geturl()
            require(url_id not in urls, 'duplicate bibliography URL; merge evidence IDs')
            urls.add(url_id)
        refs = ids(r['evidence_ids'], EID, 'reference evidence')
        require(refs <= included and not refs & mapped, 'reference evidence must map once to an included evidence ID')
        mapped.update(refs)
        for eid in refs:
            known = evidence[eid].get('publication_date')
            if known and re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', known):
                require(d and (d.startswith(known) or known.startswith(d)), 'reference date conflicts with evidence: ' + eid)
        normalized=lambda v: re.sub(r'\s+','',v or '').strip('《》').casefold()
        ident = (normalized(r.get('author')),normalized(r.get('title') or r.get('description')),r.get('date'),normalized(r.get('container')),r.get('volume'),r.get('issue'),r.get('pages'),r.get('edition'))
        require(ident not in identities, 'duplicate bibliography work; merge evidence IDs')
        identities.add(ident)
    require(mapped == included, 'bibliography must cover all and only included evidence')
    notes = {}
    for n in sequence(candidate['notes'], 'notes'):
        fields(n, ('id','text'), label='note')
        require(isinstance(n['id'], str) and re.fullmatch(r'N[0-9]{3,}', n['id']) and n['id'] not in notes and nonempty(n['text']), 'invalid note')
        require(not CITE.search(n['text']) and not NOTE.search(n['text']), 'notes cannot hide unmapped evidence or nest notes')
        notes[n['id']] = n['text']
    markers = NOTE.findall(markdown)
    require(len(markers) == len(set(markers)) and set(markers) == notes.keys(), 'note markers must match notes one-to-one')
    require('[!N' not in NOTE.sub('', markdown), 'malformed note marker')
    # Candidate is plain Markdown; generated links are exclusively owned by the renderer.
    require(not re.search(r'\]\s*\(|\[\^|<[^\n]*>', MARKER.sub('', markdown)), 'candidate links, footnotes or HTML are not allowed')


def render_publication(candidate, document, evidence, task, snapshot):
    """Render reference-level links from evidence IDs; preserve the evidence chain in JSON."""
    zh = task['language'].lower().startswith('zh')
    refs = sorted(candidate['references'], key=lambda r: ((r['author'] or r['title'] or r.get('description','')).casefold(), r['date'] or '', (r['title'] or r.get('description','')).casefold()))
    by_eid = {}
    groups = {}
    for r in refs:
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        groups.setdefault(key, []).append(r)
    def suffix(i):
        out = ''
        while i >= 0:
            out = chr(97+i%26)+out
            i = i//26-1
        return out
    published = []
    positions={id(r):i for group in groups.values() for i,r in enumerate(group)}
    for i, r in enumerate(refs, 1):
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        siblings = groups[key]
        year = key[1] + (('-' if key[1]=='n.d.' else '') + suffix(positions[id(r)]) if len(siblings)>1 else '')
        item = {**r, 'number':i, 'anchor':f'ref-{i}', 'citation_year':year, 'citation_author':r.get('short_author') or key[0]}
        published.append(item)
        for eid in r['evidence_ids']:
            by_eid[eid] = item
    notes = {n['id']: n['text'] for n in candidate['notes']}
    note_order = NOTE.findall(document['text'])
    notices = list(candidate['limitations'])
    if snapshot['retrieval_status']=='blocked':
        notices.insert(0, '上游检索未完成，本文仅为部分材料。' if zh else 'Upstream retrieval is blocked; this is a partial synthesis.')
        notices.extend(snapshot['issues']+snapshot['report_issues'])
    elif snapshot['retrieval_status']=='provisional':
        notices.append('上游检索复查为暂定结果，未进行独立复查。' if zh else 'Upstream review is provisional, not independent.')
    if candidate['review']['method'] == 'same_context':
        notices.append('综合复查在同一上下文完成，尚未独立复查。' if zh else 'Synthesis was reviewed in the same context, not independently.')
    if not candidate['units']:
        notices.append('未纳入有效证据，不能据此断言相关事实不存在。' if zh else 'No evidence included; this does not establish absence of facts.')
    notices.append('依据检索快照综合，来源主张未经独立事实核查。' if zh else 'Based on the retrieval snapshot; source claims not independently fact-checked.')
    for eid, d in candidate['dispositions'].items():
        if d['status']=='omitted' and d['important']:
            notices.append(('未纳入重要证据 ' if zh else 'Important omitted evidence ') + eid + ': ' + d['reason'])
    general = ' '.join(dict.fromkeys(notices))
    note_order = ['general'] + note_order
    notes['general'] = general
    note_num = {n:i for i,n in enumerate(note_order,1)}
    def esc(s): return html.escape(str(s), quote=True)
    def note_link(n):
        i = note_num[n]
        label = ('注' if zh else 'n') + str(i)
        return f'<sup><a id="note-back-{i}" href="#note-{i}" title="Note {i}">[{label}]</a></sup>'
    citation_groups = []
    claim_ids={p['id']:p['unit_ids'] for p in candidate['paragraphs']}
    claim_cursor=iter(())
    # One generated token per citation cluster; multiple works refer to the SAME claim.
    def citation(match):
        eids = list(dict.fromkeys(CITE.findall(match.group())))
        rows = sorted({by_eid[e]['number']:by_eid[e] for e in eids}.values(),key=lambda r:r['number'])
        j = len(citation_groups)+1
        citation_groups.append({'id':f'C{j:03}', 'paragraph_id':current, 'unit_id':next(claim_cursor), 'evidence_ids':eids,'reference_numbers':[r['number'] for r in rows]})
        if len(rows)==1:
            r=rows[0]
            return f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">（{esc(r["citation_author"])}, {esc(r["citation_year"])}）</a>' if zh else f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">({esc(r["citation_author"])}, {esc(r["citation_year"])})</a>'
        names = {r['citation_author'] for r in rows}
        name = by_eid[eids[0]]['citation_author'] + (('等' if zh else ' et al.') if len(names)>1 else '')
        nums = ', '.join(f'<a href="#{r["anchor"]}">{r["number"]}</a>' for r in rows)
        label = f'（{esc(name)}）' if zh else f'({esc(name)})'
        return f'<span class="citation" id="cite-{j}">{label}<sup>[{nums}]</sup></span>'
    current = None
    tree = document['tree']
    md_lines, html_lines = [], []
    def inline(line):
        # Interpret only original input tokens; never reprocess generated HTML.
        parts, end = [], 0
        for match in INLINE.finditer(line):
            parts.append(esc(line[end:match.start()]))
            if match[1]:
                parts.append(note_link(match[1]))
            elif match[2]:
                parts.append('<strong>' + inline(match[2]) + '</strong>')
            else:
                parts.append(citation(match))
            end = match.end()
        parts.append(esc(line[end:]))
        return ''.join(parts)

    for kind, value in document['order']:
        if kind == 'heading':
            current = None
            level, content = value['level'], esc(value['title'])
            if level == 1:
                content += note_link('general')
            anchor = '<a id="'+value['id']+'"></a>'
            md_lines.extend([anchor, '', '#'*level+' '+content, ''])
            html_lines.append(anchor+f'<h{level}>{content}</h{level}>')
            if level == 1:
                # Abstract's validated evidence IDs remain in candidate/JSON only.
                abstract_title = '摘要' if zh else 'Abstract'
                abstract = CITE.sub('', candidate['abstract']) or ('本次未纳入有效证据，无法形成实质性综合摘要。' if zh else 'No evidence was included; a substantive abstract cannot be produced.')
                abstract_html = esc(abstract)
                md_lines.extend(['---', '', '**'+abstract_title+'**', '', ('\u3000\u3000' if zh else '')+abstract_html, '', '---', ''])
                html_lines.append('<section class="abstract"><h2>'+abstract_title+'</h2><p>'+abstract_html+'</p></section>')
                diagram_md, diagram_html = render_logic_tree(tree, zh)
                md_lines.extend(diagram_md + ['', '---', ''])
                html_lines.append(diagram_html)
            continue
        current = value
        claim_cursor=iter(claim_ids[current])
        block = document['blocks'][current]
        # Parse once, render each citation once, share rendered cells/items across formats.
        md_lines.append(f'<!-- {current} -->')
        if block['kind'] == 'table':
            rows = [[inline(cell) for cell in row] for row in block['rows']]
            def cells(row, tag):
                return '<tr>'+''.join(f'<{tag}>{v}</{tag}>' for v in row)+'</tr>'
            html_lines.append('<table><thead>'+cells(rows[0],'th')+'</thead><tbody>'+''.join(cells(row,'td') for row in rows[2:])+'</tbody></table>')
            lines = ['| ' + ' | '.join(row) + ' |' for row in rows]
        elif block['kind'] in {'ol', 'ul'}:
            tag = block['kind']
            items = [(mark, inline(text)) for mark, text in block['items']]
            html_lines.append(f'<{tag}>'+''.join('<li>'+text+'</li>' for _,text in items)+f'</{tag}>')
            lines = [mark + ' ' + text for mark,text in items]
        else:
            lines = [inline(line) for line in block['lines']]
            lines[0] = lines[0].lstrip(' \t\u3000') if zh else lines[0]
            html_lines.append('<p class="body-paragraph">'+'<br>'.join(lines)+'</p>')
            if zh:
                lines[0] = '\u3000\u3000' + lines[0]
        md_lines.extend(lines + [''])
    note_heading='附注' if zh else 'Notes'
    ref_heading='参考文献' if zh else 'References'
    md_lines.extend(['','## '+note_heading,''])
    html_lines.append(f'<section class="notes"><h2>{note_heading}</h2>')
    for n in note_order:
        i=note_num[n]
        label = ('注' if zh else 'n') + str(i)
        line=f'<p id="note-{i}"><sup>[{label}]</sup> {esc(notes[n])} <a href="#note-back-{i}" aria-label="Back">↩</a></p>'
        md_lines.append(line); html_lines.append(line)
    html_lines.append('</section>')
    md_lines.extend(['','## '+ref_heading,''])
    html_lines.append(f'<section class="references"><h2>{ref_heading}</h2>')
    for r in published:
        # APA-style report entries, known fields only. Missing title uses bracket description, not a fabricated title.
        kind = r.get('type','report')
        title = (esc(r['title']) if kind in {'journal_article','chapter'} else f'<i>{esc(r["title"])}</i>') if r['title'] else f'[{esc(r["description"])}]'
        if r.get('edition') and kind != 'chapter': title+=' ('+esc(r['edition'])+')'
        d=r['date']; year=r['citation_year']
        when=year
        if d and len(d)>4 and kind in {'report','webpage'}:
            dt=date.fromisoformat(d+('-01' if len(d)==7 else ''))
            when=year+', '+dt.strftime('%B')+(f' {dt.day}' if len(d)==10 else '')
        if r['author']: entry=f'{esc(r["author"])}. ({esc(when)}). {title}.'
        else: entry=f'{title}. ({esc(when)}).'
        if kind == 'journal_article':
            entry+=' <i>'+esc(r['container'])+'</i>'
            if r.get('volume'): entry+=', <i>'+esc(r['volume'])+'</i>'
            if r.get('issue'): entry+='('+esc(r['issue'])+')'
            if r.get('pages'): entry+=', '+esc(r['pages'])
            entry+='.'
        elif kind == 'chapter':
            entry+=' In '+esc(r['editors'])+', <i>'+esc(r['container'])+'</i>'
            extras=([r['edition']] if r.get('edition') else [])+(['pp. '+r['pages']] if r.get('pages') else [])
            if extras: entry+=' ('+esc(', '.join(extras))+')'
            entry+='.'
        if kind!='journal_article' and r.get('publisher') and r['publisher']!=r['author']: entry+=' '+esc(r['publisher'])+'.'
        if r.get('url'): entry+=f' <a href="{esc(r["url"])}">{esc(r["url"])}</a>'
        line=f'<p id="{r["anchor"]}" class="reference"><span class="refnum">[{r["number"]}]</span> {entry}</p>'
        md_lines.append(line); html_lines.append(line)
        # Provenance and exact quote/location remain available without cluttering the reference line.
        detail='<details><summary>'+('来源定位与原始证据' if zh else 'Source locations and evidence')+'</summary><p>'+esc(r['provenance'])+'</p><ul>'
        for eid in r['evidence_ids']:
            e=evidence[eid]; detail+=f'<li><code>{esc(eid)}</code> · {esc(e["source"])} · {esc(e["location"])}<br>{esc(e["quote"])}</li>'
        detail+='</ul></details>'
        html_lines.append(detail)
    if not published:
        line='本次无引用文献。' if zh else 'No references cited.'
        md_lines.append(line); html_lines.append('<p>'+line+'</p>')
    html_lines.append('</section>')
    css='''body{font:17px/1.85 system-ui,"Noto Sans CJK SC",sans-serif;color:#20252b;max-width:850px;margin:48px auto;padding:0 24px}h1{font-size:1.9em;line-height:1.4}h2{font-size:1.3em;margin-top:1.8em}h3{font-size:1.13em;margin-top:1.45em}h4{font-size:1.02em;margin-top:1.2em}h2,h3,h4{line-height:1.5;margin-bottom:.65em}p{margin:0 0 1.1em}html:lang(zh) p.body-paragraph{text-indent:2em}a{color:#245d88;text-decoration:none}a:hover{text-decoration:underline}sup{font-size:.72em}section.notes,section.references{border-top:1px solid #d4d9df;margin-top:2em;font-size:.88em}.reference{padding-left:2em;text-indent:-2em;overflow-wrap:anywhere}.refnum{color:#66717d}details{font-size:.85em;color:#52606b;margin:-.7em 0 1.2em 2em}summary{cursor:pointer}li{overflow-wrap:anywhere}:target{background:#fff1bf;scroll-margin-top:20px}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:6px} @media print{body{margin:0;max-width:none}details{display:none}}'''
    css += ' .abstract{padding:1em 0 1.2em;border-top:1px solid #d4d9df;margin:1.5em 0 0}.abstract h2{font-size:1.05em;margin:0 0 .55em}.abstract p{margin:0}html:lang(zh) .abstract p{text-indent:2em}.logic-map{margin:0 0 2em;padding:1.2em 0;border-block:1px solid #d4d9df}.logic-map h2{margin:0 0 .3em}.logic-caption{color:#52606b;font-size:.82em}.logic-tree{font-size:.89em;line-height:1.55}.logic-root,.logic-node{border:1px solid #c4ced9;background:white;border-radius:6px;padding:.65em .8em;overflow-wrap:anywhere}.logic-root{background:#e5edf6;border-color:#97b0c8;font-weight:650;text-align:center}.logic-tree a{color:#223b54;display:block}.logic-tree ul{list-style:none;margin:0;padding:0 0 0 1.15em}.logic-tree li{position:relative;padding:.65em 0 0 1em;border-left:1.5px solid #95a9bd}.logic-tree li::before{content:"";position:absolute;left:0;top:1.65em;width:1em;border-top:1.5px solid #95a9bd}.logic-tree li:last-child{border-left:0}.logic-tree li:last-child::after{content:"";position:absolute;left:0;top:0;height:1.65em;border-left:1.5px solid #95a9bd}.logic-tree>ul>li>.logic-node{background:#edf2f7;font-weight:600}.logic-tree>ul>li>ul>li>.logic-node{font-weight:500}.logic-tree>ul>li>ul>li>ul>li>.logic-node{font-size:.94em}.logic-node:hover,.logic-root:hover{border-color:#245d88}.logic-tree li{overflow-wrap:break-word} @media print{.logic-node,.logic-root{break-inside:avoid}}'
    page=f'<!doctype html><html lang="{esc(task["language"])}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(task["objective"])}</title><style>{css}</style></head><body>'+ '\n'.join(html_lines)+'</body></html>\n'
    return '\n'.join(md_lines)+'\n', page, {'references':published,'citation_groups':citation_groups,'notes':[{'number':note_num[n],'id':n,'text':notes[n]} for n in note_order], 'logic_tree':tree}


def finish(project, run):
    final, work = run_paths(project, run, 'synthesize')
    require(not final.exists() and work.is_dir(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    require(request.get('schema_version') == SCHEMA and request.get('skill_version') == VERSION and request.get('run') == run, 'unsupported/mismatched prepared run')
    task = task_config(request['task'])
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(snapshot == request['input'], 'upstream changed since prepare; create new run')
    information.validate_context(request.get('verification', {}), evidence)
    if request.get('increments') and request['increments'] != increments.context(project, request['input']['retrieve_run'], evidence):
        raise ValueError('frozen increment context changed')
    candidate = decode(read_bytes(work / 'candidate.json'))
    markdown = read_bytes(work / 'candidate.md').decode('utf-8')
    document = parse_document(markdown, zh=task['language'].lower().startswith('zh'))
    stats = validate_candidate(candidate, document, evidence, task)
    synthesis_status = 'passed' if candidate['review']['method'] == 'independent_context' else 'provisional'
    status = min((snapshot['retrieval_status'], synthesis_status), key=('blocked', 'provisional', 'passed').index)
    md, page, publication = render_publication(candidate, document, evidence, task, snapshot)
    output = md.encode('utf-8')
    page = page.encode('utf-8')
    result = {**request, **{k: candidate[k] for k in ('abstract','units','dispositions','paragraphs','review','limitations')},
              'publication': publication, 'audit': {'status': status, 'synthesis_status': synthesis_status,
              'structural_status': 'passed', 'semantic_review': 'host_reported', 'source_truth': 'unverified',
              **stats, 'markdown_hash': digest(output), 'html_hash': digest(page)}}
    # Single writer. Publish all three files together by renaming a new directory on the same filesystem.
    with tempfile.TemporaryDirectory(prefix='.publish-', dir=final.parent) as tmp:
        publish = Path(tmp) / 'result'
        publish.mkdir()
        (publish / 'synthesis.md').write_bytes(output)
        (publish / 'synthesis.html').write_bytes(page)
        write_json(publish / 'synthesis.json', sealed(result))
        require(not final.exists(), 'output already exists')
        publish.rename(final)
    # Keep non-final working records only on failure. Never delete arbitrary user files.
    cleanup_errors = []
    for name in ('request.json','candidate.json','candidate.md'):
        try:
            (work / name).unlink()
        except OSError as exc:
            cleanup_errors.append(str(exc))
    try:
        work.rmdir()
    except OSError as exc:
        cleanup_errors.append(str(exc))
    return {'status': status, 'output': str(final), **result['audit'], 'cleanup_warnings': cleanup_errors}


def reuse(project, retrieve_run, run, task):
    """Check one existing publication against the requested snapshot; never write or relabel it."""
    return _reuse(project, retrieve_run, run, task)


def _reuse(project, retrieve_run, run, task, *, verified=None, historical=False):
    folder, _ = run_paths(project, run, 'synthesize')
    result = unseal(decode(read_bytes(folder / 'synthesis.json')))
    require(result.get('schema_version') == SCHEMA and result.get('skill_version') == VERSION and result.get('run') == run, 'unsupported/mismatched published run')
    require({p.name for p in folder.iterdir()}=={'synthesis.json','synthesis.md','synthesis.html'}, 'unexpected/missing publication files')
    for entry in folder.iterdir(): require(safe_path(entry).is_file(), 'invalid publication file')
    original = result['input']['retrieve_run']
    origin_snapshot,evidence = verified if verified is not None and original == retrieve_run else upstream(project,original)
    require(origin_snapshot==result['input'], 'original upstream changed')
    fields(result, ('schema_version','skill_version','run','input','task','abstract','units','dispositions','paragraphs','review','limitations','publication','audit'), ('verification','increments'), label='publication')
    information.validate_context(result.get('verification', {}), evidence)
    if result.get('increments') and result['increments'] != increments.context(project, original, evidence):
        raise ValueError('frozen increment context changed')
    require(isinstance(result['dispositions'],dict) and set(result['dispositions'])==set(evidence), 'published disposition coverage mismatch')
    audit = result['audit']
    validate_review(result['review'])
    review = result['review']['method']
    stage = 'passed' if review == 'independent_context' else 'provisional'
    status = min((origin_snapshot['retrieval_status'], stage), key=('blocked','provisional','passed').index)
    require(audit.get('status') == status and audit.get('synthesis_status') == stage and audit.get('structural_status') == 'passed' and audit.get('source_truth') == 'unverified', 'invalid published audit')
    for name, field in (('synthesis.md','markdown_hash'), ('synthesis.html','html_hash')):
        require(digest(read_bytes(folder / name)) == audit[field], 'published output hash mismatch: ' + name)
    task=task_config(task)
    snapshot=origin_snapshot if original==retrieve_run else (verified[0] if verified is not None else upstream(project,retrieve_run)[0])
    if task != result['task']: return {'status':'not_applicable','reason':'task_changed','run':run}
    if snapshot['input_identity']!=result['input']['input_identity']: return {'status':'not_applicable','reason':'input_changed','run':run}
    if not historical and information.verification_context(project, evidence, run=retrieve_run) != result.get('verification', {}):
        return {'status':'not_applicable','reason':'verification_changed','run':run}
    if not historical and increments.context(project, retrieve_run, evidence) != result.get('increments', {}):
        return {'status':'not_applicable','reason':'increments_changed','run':run}
    return {'status': status, 'run': run, 'retrieve_run': original, 'requested_retrieve_run':retrieve_run,'requested_web_captures':snapshot['web_captures'],'output': str(folder)}


def compile_file(project, run, path):
    """Compile a reviewed standalone host draft against the frozen upstream."""
    final, work = run_paths(project, run, 'synthesize')
    require(work.is_dir() and not final.exists(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(request['input'] == snapshot, 'upstream changed since prepare')
    obj = decode(read_bytes(Path(path)))
    fields(obj, ('draft','review','references'), label='reviewed draft')
    candidate, markdown = compile_draft(obj['draft'], evidence, request['task'], obj['review'])
    candidate['references'] = obj['references']
    validate_candidate(candidate, parse_document(markdown, zh=request['task']['language'].lower().startswith('zh')),
                       evidence, request['task'])
    write_json(work / 'candidate.json', candidate, overwrite=True)
    atomic(work / 'candidate.md', markdown.encode('utf-8'))
    return {'status':'prepared','work':str(work)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('prepare','compile','finish','reuse'):
        p = sub.add_parser(name)
        p.add_argument('--project', required=True)
        p.add_argument('--run', required=True)
        if name == 'compile':
            p.add_argument('--draft', required=True)
        elif name != 'finish':
            p.add_argument('--retrieve-run', required=True)
            p.add_argument('--task', required=True)
    args = parser.parse_args()
    def operation():
        if args.command == 'finish':
            return finish(args.project,args.run)
        if args.command == 'compile':
            return compile_file(args.project,args.run,args.draft)
        operation = prepare if args.command == 'prepare' else reuse
        return operation(args.project,args.retrieve_run,args.run,decode(read_bytes(Path(args.task))))
    return cli_result(operation)


if __name__ == '__main__':
    sys.exit(main())
, left, re.I):
        direction = 'up'
    elif re.search(r'(?:为|达到|等于|录得|维持在)' + qualifier + r'



# The model supplies each substantive claim once; numbering and citations are derived.
def draft_text(value, label):
    require(nonempty(value) and '\n' not in value and '\r' not in value and
            not re.search(r'<!--|-->|[\[\]<>|]|^#', value), 'invalid plain text: ' + label)
    return value.strip()


def render_claims(claims, evidence, zh, *, add_unit=None):
    parts = []
    for claim in sequence(claims, 'claims'):
        fields(claim, ('text','evidence_ids') if add_unit is None else ('text','evidence_ids','relation'),
               () if add_unit is None else ('note',), label='claim')
        statement = draft_text(claim['text'], 'claim')
        text = statement.rstrip('。！？；;!?.，,：:').rstrip()
        require(substantive(text), 'empty claim')
        refs = ids(claim['evidence_ids'], EID, 'claim')
        require(refs <= evidence.keys(), 'unknown claim evidence')
        marker = add_unit(claim, statement) if add_unit is not None else ''
        parts.append(text + ''.join('[' + eid + ']' for eid in claim['evidence_ids']) + marker)
    if not parts:
        return ''
    return ('；' if zh else '; ').join(parts) + ('。' if zh else '.')


def compile_block(block, evidence, zh, units, notes, *, unit_offset=0, note_offset=0):
    """Create a single mapped block; each claim is used exactly once."""
    kind = block.get('kind') if isinstance(block, dict) else None
    def add_unit(claim, text):
        uid = f'S{unit_offset + len(units)+1:03}'
        units.append(dict(id=uid, statement=text, evidence_ids=claim['evidence_ids'],
                          relation=draft_text(claim['relation'], 'relation')))
        if 'note' not in claim:
            return ''
        nid = f'N{note_offset + len(notes)+1:03}'
        notes.append(dict(id=nid, text=draft_text(claim['note'], 'note')))
        return '[!' + nid + ']'

    def render(claims):
        value = render_claims(claims, evidence, zh, add_unit=add_unit)
        require(bool(value), 'body block needs a claim')
        return value

    if kind == 'paragraph':
        fields(block, ('kind','claims'), label='paragraph')
        return render(block['claims'])
    if kind in {'ul','ol'}:
        fields(block, ('kind','items'), label='list')
        return '\n'.join(('- ' if kind == 'ul' else f'{i}. ') + render(item)
                         for i,item in enumerate(sequence(block['items'],'items'),1))
    if kind == 'table':
        fields(block, ('kind','headers','rows'), label='table')
        headers = [draft_text(v,'table header') for v in sequence(block['headers'],'headers')]
        require(bool(headers), 'table needs headers')
        rows = [headers, ['---']*len(headers)]
        for row in sequence(block['rows'],'rows'):
            require(isinstance(row,list) and len(row)==len(headers), 'table column count mismatch')
            rows.append([draft_text(cell,'table label') if isinstance(cell,str) else render(cell)
                         for cell in row])
        return '\n'.join('| ' + ' | '.join(row) + ' |' for row in rows)
    raise ValueError('invalid draft block kind')


def compile_draft(draft, evidence, task, review):
    fields(draft, ('title','blocks','abstract','important_evidence','omissions','limitations'), label='draft')
    zh = task['language'].lower().startswith('zh')
    title = draft_text(draft['title'],'title')
    lines, units, paragraphs, notes = ['# ' + title], [], [], []
    counts = [0,0,0]
    for block in sequence(draft['blocks'],'blocks'):
        if isinstance(block,dict) and block.get('kind') == 'heading':
            fields(block, ('kind','level','title'), label='heading')
            level = block['level']
            require(type(level) is int and 2<=level<=4, 'invalid heading level')
            text = draft_text(block['title'],'heading')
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
    used = {}
    for unit in units:
        for eid in unit['evidence_ids']:
            used[eid] = max(used.get(eid,0),len(unit['evidence_ids']))
    important = set(strings(draft['important_evidence'],'important evidence',allow_empty=True))
    require(important <= evidence.keys(), 'unknown important evidence')
    omissions = draft['omissions']
    require(isinstance(omissions,dict) and set(omissions)==set(evidence)-set(used) and
            all(nonempty(v) for v in omissions.values()), 'omissions must explain every unused evidence ID')
    dispositions = {eid: dict(status='merged' if used[eid]>1 else 'included',important=eid in important)
                    if eid in used else dict(status='omitted',important=eid in important,reason=omissions[eid])
                    for eid in evidence}
    abstract = render_claims(draft['abstract'], evidence, zh)
    candidate = dict(abstract=abstract,units=units,paragraphs=paragraphs,notes=notes,
                     dispositions=dispositions,limitations=draft['limitations'],review=review,references=[])
    return candidate, '\n\n'.join(lines)+'\n'


def validate_candidate(candidate, document, evidence, task):
    fields(candidate, ('units','dispositions','paragraphs','review','limitations','references','notes','abstract'), label='candidate')
    units = {}
    reverse = {eid: set() for eid in evidence}
    for u in sequence(candidate['units'], 'units'):
        fields(u, ('id','statement','evidence_ids','relation'), label='unit')
        uid = u['id']
        require(isinstance(uid, str) and re.fullmatch(r'S[0-9]{3,}', uid) and uid not in units, 'invalid/duplicate unit ID')
        require(nonempty(u['statement']) and nonempty(u['relation']), 'missing unit statement/relation')
        refs = ids(u['evidence_ids'], EID, uid)
        require(refs <= evidence.keys(), 'unknown evidence in ' + uid)
        units[uid] = refs
        for eid in refs:
            reverse[eid].add(uid)
    dispositions = candidate['dispositions']
    require(isinstance(dispositions, dict) and dispositions.keys() == evidence.keys(), 'dispositions must cover exactly all input evidence')
    for eid, d in dispositions.items():
        fields(d, ('status','important'), ('reason',), 'disposition ' + eid)
        require(type(d['important']) is bool, 'importance must be boolean: ' + eid)
        refs = reverse[eid]
        if d['status'] == 'omitted':
            require(not refs and nonempty(d.get('reason')), 'omitted evidence needs reason and no unit: ' + eid)
        else:
            require(d['status'] in {'included','merged'} and refs and 'reason' not in d, 'invalid inclusion disposition: ' + eid)
            if d['status'] == 'merged':
                require(any(len(units[uid]) > 1 for uid in refs), 'merged evidence needs a multi-evidence unit: ' + eid)
    blocks = document['blocks']
    used_units = set()
    seen = set()
    for p in sequence(candidate['paragraphs'], 'paragraphs'):
        fields(p, ('id','unit_ids'), label='paragraph')
        pid = p['id']
        require(isinstance(pid, str) and pid in blocks and pid not in seen, 'unknown/duplicate paragraph')
        refs = ids(p['unit_ids'], r'S[0-9]{3,}', pid)
        require(refs <= units.keys(), 'unknown unit in ' + pid)
        text = '\n'.join(block_lines(blocks[pid]))
        reject_manual_citations(CITE.sub('', text), pid)
        groups=block_claim_groups(blocks[pid],pid)
        require(len(groups)==len(p['unit_ids']), 'one citation cluster required per claim unit: '+pid
                + f" ({len(groups)} clusters, {len(p['unit_ids'])} units)")
        for uid,cited in zip(p['unit_ids'],groups):
            require(set(cited)==units[uid], 'citation cluster/claim mismatch: '+pid)
            check_claim_group(cited,evidence,pid)
        # Catch malformed bracket-style references as well as valid-looking unknown IDs.
        require(not re.search(r'\[\^?E[0-9A-Fa-f][^\]\n]*\]', CITE.sub('', text)), 'malformed evidence citation: ' + pid)
        seen.add(pid)
        used_units.update(refs)
    require(seen == blocks.keys() and used_units == units.keys(), 'unmapped paragraph or unused unit')
    require(list(blocks) == [p['id'] for p in candidate['paragraphs']], 'paragraph order mismatch')
    # A no-evidence/no-inclusion result is explicit, not a fabricated factual paragraph.
    review = candidate['review']
    validate_review(review)
    strings(candidate['limitations'], 'limitations', allow_empty=True)
    included = {eid for eid, d in dispositions.items() if d['status'] != 'omitted'}
    try:
        validate_abstract(candidate['abstract'], included, evidence)
    except ValueError as exc:
        raise InvalidAbstract(str(exc)) from exc
    important={eid for eid,d in dispositions.items() if d['important']}
    require(not important or bool(important & included), 'all important evidence omitted; revise task scope or candidate')
    tree = document['tree']
    validate_publication(candidate, document['text'], evidence, included)
    metric = 'han_characters' if task['language'].lower().startswith('zh') else 'words'
    count = count_length('\n'.join(line for b in blocks.values() for line in block_lines(b)), metric)
    omitted = {eid for eid, d in dispositions.items() if d['status'] == 'omitted'}
    return {'body_length': {'metric': metric, 'count': count}, 'evidence_count': len(evidence),
            'disposition_count': len(dispositions), 'disposition_coverage': 1.0 if evidence else None,
            'important_count': len(important), 'important_included_count': len(important - omitted),
            'important_inclusion_rate': len(important - omitted) / len(important) if important else None,
            'omitted_count': len(omitted), 'paragraph_count': len(blocks), 'unit_count': len(units),
            'abstract_length': {'metric': metric, 'count': count_length(candidate['abstract'],metric)},
            'logic_node_count': len(tree)}


def validate_publication(candidate, markdown, evidence, included):
    mapped = set()
    identities = set()
    urls=set()
    for r in sequence(candidate['references'], 'references'):
        fields(r, ('author','date','title','provenance','evidence_ids'), ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'), 'reference')
        for key in ('author','date','title'):
            require(r[key] is None or nonempty(r[key]), 'invalid reference ' + key)
        for key in ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'):
            require(key not in r or nonempty(r[key]), 'invalid optional reference ' + key)
        require(not any(re.search(r'\[!N|\[E[0-9a-f]{24}\]|\*\*', v) for k, v in r.items() if isinstance(v, str) and k not in {'url','provenance'}), 'reserved inline marker in bibliography metadata')
        require(nonempty(r['provenance']), 'reference metadata provenance required')
        require(r['title'] or r.get('description'), 'missing title requires factual bracketed description')
        require(not r.get('short_author') or r['author'], 'short author requires known author')
        kind = r.get('type', 'report')
        require(kind in {'report','book','journal_article','chapter','webpage'}, 'unsupported reference type')
        allowed = {'report':{'edition'},'book':{'edition'},'journal_article':{'container','volume','issue','pages'},'chapter':{'container','editors','pages','edition'},'webpage':set()}[kind]
        require(set(r) & {'container','volume','issue','pages','editors','edition'} <= allowed, 'metadata fields incompatible with reference type')
        if kind in {'journal_article','chapter'}:
            require(nonempty(r.get('container')), 'container title required for journal/chapter')
        if kind == 'chapter':
            require(nonempty(r.get('editors')), 'chapter editor(s) required')
        d = r['date']
        if d:
            require(re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', d), 'invalid publication date')
            date.fromisoformat(d + ('-01-01' if len(d)==4 else '-01' if len(d)==7 else ''))
        if r.get('url'):
            u = urlsplit(r['url'])
            require(u.scheme in {'http','https'} and u.netloc and not u.username and not u.password and not any(c.isspace() for c in r['url']), 'unsafe bibliography URL')
            url_id=u._replace(fragment='').geturl()
            require(url_id not in urls, 'duplicate bibliography URL; merge evidence IDs')
            urls.add(url_id)
        refs = ids(r['evidence_ids'], EID, 'reference evidence')
        require(refs <= included and not refs & mapped, 'reference evidence must map once to an included evidence ID')
        mapped.update(refs)
        for eid in refs:
            known = evidence[eid].get('publication_date')
            if known and re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', known):
                require(d and (d.startswith(known) or known.startswith(d)), 'reference date conflicts with evidence: ' + eid)
        normalized=lambda v: re.sub(r'\s+','',v or '').strip('《》').casefold()
        ident = (normalized(r.get('author')),normalized(r.get('title') or r.get('description')),r.get('date'),normalized(r.get('container')),r.get('volume'),r.get('issue'),r.get('pages'),r.get('edition'))
        require(ident not in identities, 'duplicate bibliography work; merge evidence IDs')
        identities.add(ident)
    require(mapped == included, 'bibliography must cover all and only included evidence')
    notes = {}
    for n in sequence(candidate['notes'], 'notes'):
        fields(n, ('id','text'), label='note')
        require(isinstance(n['id'], str) and re.fullmatch(r'N[0-9]{3,}', n['id']) and n['id'] not in notes and nonempty(n['text']), 'invalid note')
        require(not CITE.search(n['text']) and not NOTE.search(n['text']), 'notes cannot hide unmapped evidence or nest notes')
        notes[n['id']] = n['text']
    markers = NOTE.findall(markdown)
    require(len(markers) == len(set(markers)) and set(markers) == notes.keys(), 'note markers must match notes one-to-one')
    require('[!N' not in NOTE.sub('', markdown), 'malformed note marker')
    # Candidate is plain Markdown; generated links are exclusively owned by the renderer.
    require(not re.search(r'\]\s*\(|\[\^|<[^\n]*>', MARKER.sub('', markdown)), 'candidate links, footnotes or HTML are not allowed')


def render_publication(candidate, document, evidence, task, snapshot):
    """Render reference-level links from evidence IDs; preserve the evidence chain in JSON."""
    zh = task['language'].lower().startswith('zh')
    refs = sorted(candidate['references'], key=lambda r: ((r['author'] or r['title'] or r.get('description','')).casefold(), r['date'] or '', (r['title'] or r.get('description','')).casefold()))
    by_eid = {}
    groups = {}
    for r in refs:
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        groups.setdefault(key, []).append(r)
    def suffix(i):
        out = ''
        while i >= 0:
            out = chr(97+i%26)+out
            i = i//26-1
        return out
    published = []
    positions={id(r):i for group in groups.values() for i,r in enumerate(group)}
    for i, r in enumerate(refs, 1):
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        siblings = groups[key]
        year = key[1] + (('-' if key[1]=='n.d.' else '') + suffix(positions[id(r)]) if len(siblings)>1 else '')
        item = {**r, 'number':i, 'anchor':f'ref-{i}', 'citation_year':year, 'citation_author':r.get('short_author') or key[0]}
        published.append(item)
        for eid in r['evidence_ids']:
            by_eid[eid] = item
    notes = {n['id']: n['text'] for n in candidate['notes']}
    note_order = NOTE.findall(document['text'])
    notices = list(candidate['limitations'])
    if snapshot['retrieval_status']=='blocked':
        notices.insert(0, '上游检索未完成，本文仅为部分材料。' if zh else 'Upstream retrieval is blocked; this is a partial synthesis.')
        notices.extend(snapshot['issues']+snapshot['report_issues'])
    elif snapshot['retrieval_status']=='provisional':
        notices.append('上游检索复查为暂定结果，未进行独立复查。' if zh else 'Upstream review is provisional, not independent.')
    if candidate['review']['method'] == 'same_context':
        notices.append('综合复查在同一上下文完成，尚未独立复查。' if zh else 'Synthesis was reviewed in the same context, not independently.')
    if not candidate['units']:
        notices.append('未纳入有效证据，不能据此断言相关事实不存在。' if zh else 'No evidence included; this does not establish absence of facts.')
    notices.append('依据检索快照综合，来源主张未经独立事实核查。' if zh else 'Based on the retrieval snapshot; source claims not independently fact-checked.')
    for eid, d in candidate['dispositions'].items():
        if d['status']=='omitted' and d['important']:
            notices.append(('未纳入重要证据 ' if zh else 'Important omitted evidence ') + eid + ': ' + d['reason'])
    general = ' '.join(dict.fromkeys(notices))
    note_order = ['general'] + note_order
    notes['general'] = general
    note_num = {n:i for i,n in enumerate(note_order,1)}
    def esc(s): return html.escape(str(s), quote=True)
    def note_link(n):
        i = note_num[n]
        label = ('注' if zh else 'n') + str(i)
        return f'<sup><a id="note-back-{i}" href="#note-{i}" title="Note {i}">[{label}]</a></sup>'
    citation_groups = []
    claim_ids={p['id']:p['unit_ids'] for p in candidate['paragraphs']}
    claim_cursor=iter(())
    # One generated token per citation cluster; multiple works refer to the SAME claim.
    def citation(match):
        eids = list(dict.fromkeys(CITE.findall(match.group())))
        rows = sorted({by_eid[e]['number']:by_eid[e] for e in eids}.values(),key=lambda r:r['number'])
        j = len(citation_groups)+1
        citation_groups.append({'id':f'C{j:03}', 'paragraph_id':current, 'unit_id':next(claim_cursor), 'evidence_ids':eids,'reference_numbers':[r['number'] for r in rows]})
        if len(rows)==1:
            r=rows[0]
            return f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">（{esc(r["citation_author"])}, {esc(r["citation_year"])}）</a>' if zh else f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">({esc(r["citation_author"])}, {esc(r["citation_year"])})</a>'
        names = {r['citation_author'] for r in rows}
        name = by_eid[eids[0]]['citation_author'] + (('等' if zh else ' et al.') if len(names)>1 else '')
        nums = ', '.join(f'<a href="#{r["anchor"]}">{r["number"]}</a>' for r in rows)
        label = f'（{esc(name)}）' if zh else f'({esc(name)})'
        return f'<span class="citation" id="cite-{j}">{label}<sup>[{nums}]</sup></span>'
    current = None
    tree = document['tree']
    md_lines, html_lines = [], []
    def inline(line):
        # Interpret only original input tokens; never reprocess generated HTML.
        parts, end = [], 0
        for match in INLINE.finditer(line):
            parts.append(esc(line[end:match.start()]))
            if match[1]:
                parts.append(note_link(match[1]))
            elif match[2]:
                parts.append('<strong>' + inline(match[2]) + '</strong>')
            else:
                parts.append(citation(match))
            end = match.end()
        parts.append(esc(line[end:]))
        return ''.join(parts)

    for kind, value in document['order']:
        if kind == 'heading':
            current = None
            level, content = value['level'], esc(value['title'])
            if level == 1:
                content += note_link('general')
            anchor = '<a id="'+value['id']+'"></a>'
            md_lines.extend([anchor, '', '#'*level+' '+content, ''])
            html_lines.append(anchor+f'<h{level}>{content}</h{level}>')
            if level == 1:
                # Abstract's validated evidence IDs remain in candidate/JSON only.
                abstract_title = '摘要' if zh else 'Abstract'
                abstract = CITE.sub('', candidate['abstract']) or ('本次未纳入有效证据，无法形成实质性综合摘要。' if zh else 'No evidence was included; a substantive abstract cannot be produced.')
                abstract_html = esc(abstract)
                md_lines.extend(['---', '', '**'+abstract_title+'**', '', ('\u3000\u3000' if zh else '')+abstract_html, '', '---', ''])
                html_lines.append('<section class="abstract"><h2>'+abstract_title+'</h2><p>'+abstract_html+'</p></section>')
                diagram_md, diagram_html = render_logic_tree(tree, zh)
                md_lines.extend(diagram_md + ['', '---', ''])
                html_lines.append(diagram_html)
            continue
        current = value
        claim_cursor=iter(claim_ids[current])
        block = document['blocks'][current]
        # Parse once, render each citation once, share rendered cells/items across formats.
        md_lines.append(f'<!-- {current} -->')
        if block['kind'] == 'table':
            rows = [[inline(cell) for cell in row] for row in block['rows']]
            def cells(row, tag):
                return '<tr>'+''.join(f'<{tag}>{v}</{tag}>' for v in row)+'</tr>'
            html_lines.append('<table><thead>'+cells(rows[0],'th')+'</thead><tbody>'+''.join(cells(row,'td') for row in rows[2:])+'</tbody></table>')
            lines = ['| ' + ' | '.join(row) + ' |' for row in rows]
        elif block['kind'] in {'ol', 'ul'}:
            tag = block['kind']
            items = [(mark, inline(text)) for mark, text in block['items']]
            html_lines.append(f'<{tag}>'+''.join('<li>'+text+'</li>' for _,text in items)+f'</{tag}>')
            lines = [mark + ' ' + text for mark,text in items]
        else:
            lines = [inline(line) for line in block['lines']]
            lines[0] = lines[0].lstrip(' \t\u3000') if zh else lines[0]
            html_lines.append('<p class="body-paragraph">'+'<br>'.join(lines)+'</p>')
            if zh:
                lines[0] = '\u3000\u3000' + lines[0]
        md_lines.extend(lines + [''])
    note_heading='附注' if zh else 'Notes'
    ref_heading='参考文献' if zh else 'References'
    md_lines.extend(['','## '+note_heading,''])
    html_lines.append(f'<section class="notes"><h2>{note_heading}</h2>')
    for n in note_order:
        i=note_num[n]
        label = ('注' if zh else 'n') + str(i)
        line=f'<p id="note-{i}"><sup>[{label}]</sup> {esc(notes[n])} <a href="#note-back-{i}" aria-label="Back">↩</a></p>'
        md_lines.append(line); html_lines.append(line)
    html_lines.append('</section>')
    md_lines.extend(['','## '+ref_heading,''])
    html_lines.append(f'<section class="references"><h2>{ref_heading}</h2>')
    for r in published:
        # APA-style report entries, known fields only. Missing title uses bracket description, not a fabricated title.
        kind = r.get('type','report')
        title = (esc(r['title']) if kind in {'journal_article','chapter'} else f'<i>{esc(r["title"])}</i>') if r['title'] else f'[{esc(r["description"])}]'
        if r.get('edition') and kind != 'chapter': title+=' ('+esc(r['edition'])+')'
        d=r['date']; year=r['citation_year']
        when=year
        if d and len(d)>4 and kind in {'report','webpage'}:
            dt=date.fromisoformat(d+('-01' if len(d)==7 else ''))
            when=year+', '+dt.strftime('%B')+(f' {dt.day}' if len(d)==10 else '')
        if r['author']: entry=f'{esc(r["author"])}. ({esc(when)}). {title}.'
        else: entry=f'{title}. ({esc(when)}).'
        if kind == 'journal_article':
            entry+=' <i>'+esc(r['container'])+'</i>'
            if r.get('volume'): entry+=', <i>'+esc(r['volume'])+'</i>'
            if r.get('issue'): entry+='('+esc(r['issue'])+')'
            if r.get('pages'): entry+=', '+esc(r['pages'])
            entry+='.'
        elif kind == 'chapter':
            entry+=' In '+esc(r['editors'])+', <i>'+esc(r['container'])+'</i>'
            extras=([r['edition']] if r.get('edition') else [])+(['pp. '+r['pages']] if r.get('pages') else [])
            if extras: entry+=' ('+esc(', '.join(extras))+')'
            entry+='.'
        if kind!='journal_article' and r.get('publisher') and r['publisher']!=r['author']: entry+=' '+esc(r['publisher'])+'.'
        if r.get('url'): entry+=f' <a href="{esc(r["url"])}">{esc(r["url"])}</a>'
        line=f'<p id="{r["anchor"]}" class="reference"><span class="refnum">[{r["number"]}]</span> {entry}</p>'
        md_lines.append(line); html_lines.append(line)
        # Provenance and exact quote/location remain available without cluttering the reference line.
        detail='<details><summary>'+('来源定位与原始证据' if zh else 'Source locations and evidence')+'</summary><p>'+esc(r['provenance'])+'</p><ul>'
        for eid in r['evidence_ids']:
            e=evidence[eid]; detail+=f'<li><code>{esc(eid)}</code> · {esc(e["source"])} · {esc(e["location"])}<br>{esc(e["quote"])}</li>'
        detail+='</ul></details>'
        html_lines.append(detail)
    if not published:
        line='本次无引用文献。' if zh else 'No references cited.'
        md_lines.append(line); html_lines.append('<p>'+line+'</p>')
    html_lines.append('</section>')
    css='''body{font:17px/1.85 system-ui,"Noto Sans CJK SC",sans-serif;color:#20252b;max-width:850px;margin:48px auto;padding:0 24px}h1{font-size:1.9em;line-height:1.4}h2{font-size:1.3em;margin-top:1.8em}h3{font-size:1.13em;margin-top:1.45em}h4{font-size:1.02em;margin-top:1.2em}h2,h3,h4{line-height:1.5;margin-bottom:.65em}p{margin:0 0 1.1em}html:lang(zh) p.body-paragraph{text-indent:2em}a{color:#245d88;text-decoration:none}a:hover{text-decoration:underline}sup{font-size:.72em}section.notes,section.references{border-top:1px solid #d4d9df;margin-top:2em;font-size:.88em}.reference{padding-left:2em;text-indent:-2em;overflow-wrap:anywhere}.refnum{color:#66717d}details{font-size:.85em;color:#52606b;margin:-.7em 0 1.2em 2em}summary{cursor:pointer}li{overflow-wrap:anywhere}:target{background:#fff1bf;scroll-margin-top:20px}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:6px} @media print{body{margin:0;max-width:none}details{display:none}}'''
    css += ' .abstract{padding:1em 0 1.2em;border-top:1px solid #d4d9df;margin:1.5em 0 0}.abstract h2{font-size:1.05em;margin:0 0 .55em}.abstract p{margin:0}html:lang(zh) .abstract p{text-indent:2em}.logic-map{margin:0 0 2em;padding:1.2em 0;border-block:1px solid #d4d9df}.logic-map h2{margin:0 0 .3em}.logic-caption{color:#52606b;font-size:.82em}.logic-tree{font-size:.89em;line-height:1.55}.logic-root,.logic-node{border:1px solid #c4ced9;background:white;border-radius:6px;padding:.65em .8em;overflow-wrap:anywhere}.logic-root{background:#e5edf6;border-color:#97b0c8;font-weight:650;text-align:center}.logic-tree a{color:#223b54;display:block}.logic-tree ul{list-style:none;margin:0;padding:0 0 0 1.15em}.logic-tree li{position:relative;padding:.65em 0 0 1em;border-left:1.5px solid #95a9bd}.logic-tree li::before{content:"";position:absolute;left:0;top:1.65em;width:1em;border-top:1.5px solid #95a9bd}.logic-tree li:last-child{border-left:0}.logic-tree li:last-child::after{content:"";position:absolute;left:0;top:0;height:1.65em;border-left:1.5px solid #95a9bd}.logic-tree>ul>li>.logic-node{background:#edf2f7;font-weight:600}.logic-tree>ul>li>ul>li>.logic-node{font-weight:500}.logic-tree>ul>li>ul>li>ul>li>.logic-node{font-size:.94em}.logic-node:hover,.logic-root:hover{border-color:#245d88}.logic-tree li{overflow-wrap:break-word} @media print{.logic-node,.logic-root{break-inside:avoid}}'
    page=f'<!doctype html><html lang="{esc(task["language"])}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(task["objective"])}</title><style>{css}</style></head><body>'+ '\n'.join(html_lines)+'</body></html>\n'
    return '\n'.join(md_lines)+'\n', page, {'references':published,'citation_groups':citation_groups,'notes':[{'number':note_num[n],'id':n,'text':notes[n]} for n in note_order], 'logic_tree':tree}


def finish(project, run):
    final, work = run_paths(project, run, 'synthesize')
    require(not final.exists() and work.is_dir(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    require(request.get('schema_version') == SCHEMA and request.get('skill_version') == VERSION and request.get('run') == run, 'unsupported/mismatched prepared run')
    task = task_config(request['task'])
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(snapshot == request['input'], 'upstream changed since prepare; create new run')
    information.validate_context(request.get('verification', {}), evidence)
    if request.get('increments') and request['increments'] != increments.context(project, request['input']['retrieve_run'], evidence):
        raise ValueError('frozen increment context changed')
    candidate = decode(read_bytes(work / 'candidate.json'))
    markdown = read_bytes(work / 'candidate.md').decode('utf-8')
    document = parse_document(markdown, zh=task['language'].lower().startswith('zh'))
    stats = validate_candidate(candidate, document, evidence, task)
    synthesis_status = 'passed' if candidate['review']['method'] == 'independent_context' else 'provisional'
    status = min((snapshot['retrieval_status'], synthesis_status), key=('blocked', 'provisional', 'passed').index)
    md, page, publication = render_publication(candidate, document, evidence, task, snapshot)
    output = md.encode('utf-8')
    page = page.encode('utf-8')
    result = {**request, **{k: candidate[k] for k in ('abstract','units','dispositions','paragraphs','review','limitations')},
              'publication': publication, 'audit': {'status': status, 'synthesis_status': synthesis_status,
              'structural_status': 'passed', 'semantic_review': 'host_reported', 'source_truth': 'unverified',
              **stats, 'markdown_hash': digest(output), 'html_hash': digest(page)}}
    # Single writer. Publish all three files together by renaming a new directory on the same filesystem.
    with tempfile.TemporaryDirectory(prefix='.publish-', dir=final.parent) as tmp:
        publish = Path(tmp) / 'result'
        publish.mkdir()
        (publish / 'synthesis.md').write_bytes(output)
        (publish / 'synthesis.html').write_bytes(page)
        write_json(publish / 'synthesis.json', sealed(result))
        require(not final.exists(), 'output already exists')
        publish.rename(final)
    # Keep non-final working records only on failure. Never delete arbitrary user files.
    cleanup_errors = []
    for name in ('request.json','candidate.json','candidate.md'):
        try:
            (work / name).unlink()
        except OSError as exc:
            cleanup_errors.append(str(exc))
    try:
        work.rmdir()
    except OSError as exc:
        cleanup_errors.append(str(exc))
    return {'status': status, 'output': str(final), **result['audit'], 'cleanup_warnings': cleanup_errors}


def reuse(project, retrieve_run, run, task):
    """Check one existing publication against the requested snapshot; never write or relabel it."""
    return _reuse(project, retrieve_run, run, task)


def _reuse(project, retrieve_run, run, task, *, verified=None, historical=False):
    folder, _ = run_paths(project, run, 'synthesize')
    result = unseal(decode(read_bytes(folder / 'synthesis.json')))
    require(result.get('schema_version') == SCHEMA and result.get('skill_version') == VERSION and result.get('run') == run, 'unsupported/mismatched published run')
    require({p.name for p in folder.iterdir()}=={'synthesis.json','synthesis.md','synthesis.html'}, 'unexpected/missing publication files')
    for entry in folder.iterdir(): require(safe_path(entry).is_file(), 'invalid publication file')
    original = result['input']['retrieve_run']
    origin_snapshot,evidence = verified if verified is not None and original == retrieve_run else upstream(project,original)
    require(origin_snapshot==result['input'], 'original upstream changed')
    fields(result, ('schema_version','skill_version','run','input','task','abstract','units','dispositions','paragraphs','review','limitations','publication','audit'), ('verification','increments'), label='publication')
    information.validate_context(result.get('verification', {}), evidence)
    if result.get('increments') and result['increments'] != increments.context(project, original, evidence):
        raise ValueError('frozen increment context changed')
    require(isinstance(result['dispositions'],dict) and set(result['dispositions'])==set(evidence), 'published disposition coverage mismatch')
    audit = result['audit']
    validate_review(result['review'])
    review = result['review']['method']
    stage = 'passed' if review == 'independent_context' else 'provisional'
    status = min((origin_snapshot['retrieval_status'], stage), key=('blocked','provisional','passed').index)
    require(audit.get('status') == status and audit.get('synthesis_status') == stage and audit.get('structural_status') == 'passed' and audit.get('source_truth') == 'unverified', 'invalid published audit')
    for name, field in (('synthesis.md','markdown_hash'), ('synthesis.html','html_hash')):
        require(digest(read_bytes(folder / name)) == audit[field], 'published output hash mismatch: ' + name)
    task=task_config(task)
    snapshot=origin_snapshot if original==retrieve_run else (verified[0] if verified is not None else upstream(project,retrieve_run)[0])
    if task != result['task']: return {'status':'not_applicable','reason':'task_changed','run':run}
    if snapshot['input_identity']!=result['input']['input_identity']: return {'status':'not_applicable','reason':'input_changed','run':run}
    if not historical and information.verification_context(project, evidence, run=retrieve_run) != result.get('verification', {}):
        return {'status':'not_applicable','reason':'verification_changed','run':run}
    if not historical and increments.context(project, retrieve_run, evidence) != result.get('increments', {}):
        return {'status':'not_applicable','reason':'increments_changed','run':run}
    return {'status': status, 'run': run, 'retrieve_run': original, 'requested_retrieve_run':retrieve_run,'requested_web_captures':snapshot['web_captures'],'output': str(folder)}


def compile_file(project, run, path):
    """Compile a reviewed standalone host draft against the frozen upstream."""
    final, work = run_paths(project, run, 'synthesize')
    require(work.is_dir() and not final.exists(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(request['input'] == snapshot, 'upstream changed since prepare')
    obj = decode(read_bytes(Path(path)))
    fields(obj, ('draft','review','references'), label='reviewed draft')
    candidate, markdown = compile_draft(obj['draft'], evidence, request['task'], obj['review'])
    candidate['references'] = obj['references']
    validate_candidate(candidate, parse_document(markdown, zh=request['task']['language'].lower().startswith('zh')),
                       evidence, request['task'])
    write_json(work / 'candidate.json', candidate, overwrite=True)
    atomic(work / 'candidate.md', markdown.encode('utf-8'))
    return {'status':'prepared','work':str(work)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('prepare','compile','finish','reuse'):
        p = sub.add_parser(name)
        p.add_argument('--project', required=True)
        p.add_argument('--run', required=True)
        if name == 'compile':
            p.add_argument('--draft', required=True)
        elif name != 'finish':
            p.add_argument('--retrieve-run', required=True)
            p.add_argument('--task', required=True)
    args = parser.parse_args()
    def operation():
        if args.command == 'finish':
            return finish(args.project,args.run)
        if args.command == 'compile':
            return compile_file(args.project,args.run,args.draft)
        operation = prepare if args.command == 'prepare' else reuse
        return operation(args.project,args.retrieve_run,args.run,decode(read_bytes(Path(args.task))))
    return cli_result(operation)


if __name__ == '__main__':
    sys.exit(main())
, left) or re.search(r'\b(?:was|were|is|stood at|reached|equaled|of)' + english + r'



# The model supplies each substantive claim once; numbering and citations are derived.
def draft_text(value, label):
    require(nonempty(value) and '\n' not in value and '\r' not in value and
            not re.search(r'<!--|-->|[\[\]<>|]|^#', value), 'invalid plain text: ' + label)
    return value.strip()


def render_claims(claims, evidence, zh, *, add_unit=None):
    parts = []
    for claim in sequence(claims, 'claims'):
        fields(claim, ('text','evidence_ids') if add_unit is None else ('text','evidence_ids','relation'),
               () if add_unit is None else ('note',), label='claim')
        statement = draft_text(claim['text'], 'claim')
        text = statement.rstrip('。！？；;!?.，,：:').rstrip()
        require(substantive(text), 'empty claim')
        refs = ids(claim['evidence_ids'], EID, 'claim')
        require(refs <= evidence.keys(), 'unknown claim evidence')
        marker = add_unit(claim, statement) if add_unit is not None else ''
        parts.append(text + ''.join('[' + eid + ']' for eid in claim['evidence_ids']) + marker)
    if not parts:
        return ''
    return ('；' if zh else '; ').join(parts) + ('。' if zh else '.')


def compile_block(block, evidence, zh, units, notes, *, unit_offset=0, note_offset=0):
    """Create a single mapped block; each claim is used exactly once."""
    kind = block.get('kind') if isinstance(block, dict) else None
    def add_unit(claim, text):
        uid = f'S{unit_offset + len(units)+1:03}'
        units.append(dict(id=uid, statement=text, evidence_ids=claim['evidence_ids'],
                          relation=draft_text(claim['relation'], 'relation')))
        if 'note' not in claim:
            return ''
        nid = f'N{note_offset + len(notes)+1:03}'
        notes.append(dict(id=nid, text=draft_text(claim['note'], 'note')))
        return '[!' + nid + ']'

    def render(claims):
        value = render_claims(claims, evidence, zh, add_unit=add_unit)
        require(bool(value), 'body block needs a claim')
        return value

    if kind == 'paragraph':
        fields(block, ('kind','claims'), label='paragraph')
        return render(block['claims'])
    if kind in {'ul','ol'}:
        fields(block, ('kind','items'), label='list')
        return '\n'.join(('- ' if kind == 'ul' else f'{i}. ') + render(item)
                         for i,item in enumerate(sequence(block['items'],'items'),1))
    if kind == 'table':
        fields(block, ('kind','headers','rows'), label='table')
        headers = [draft_text(v,'table header') for v in sequence(block['headers'],'headers')]
        require(bool(headers), 'table needs headers')
        rows = [headers, ['---']*len(headers)]
        for row in sequence(block['rows'],'rows'):
            require(isinstance(row,list) and len(row)==len(headers), 'table column count mismatch')
            rows.append([draft_text(cell,'table label') if isinstance(cell,str) else render(cell)
                         for cell in row])
        return '\n'.join('| ' + ' | '.join(row) + ' |' for row in rows)
    raise ValueError('invalid draft block kind')


def compile_draft(draft, evidence, task, review):
    fields(draft, ('title','blocks','abstract','important_evidence','omissions','limitations'), label='draft')
    zh = task['language'].lower().startswith('zh')
    title = draft_text(draft['title'],'title')
    lines, units, paragraphs, notes = ['# ' + title], [], [], []
    counts = [0,0,0]
    for block in sequence(draft['blocks'],'blocks'):
        if isinstance(block,dict) and block.get('kind') == 'heading':
            fields(block, ('kind','level','title'), label='heading')
            level = block['level']
            require(type(level) is int and 2<=level<=4, 'invalid heading level')
            text = draft_text(block['title'],'heading')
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
    used = {}
    for unit in units:
        for eid in unit['evidence_ids']:
            used[eid] = max(used.get(eid,0),len(unit['evidence_ids']))
    important = set(strings(draft['important_evidence'],'important evidence',allow_empty=True))
    require(important <= evidence.keys(), 'unknown important evidence')
    omissions = draft['omissions']
    require(isinstance(omissions,dict) and set(omissions)==set(evidence)-set(used) and
            all(nonempty(v) for v in omissions.values()), 'omissions must explain every unused evidence ID')
    dispositions = {eid: dict(status='merged' if used[eid]>1 else 'included',important=eid in important)
                    if eid in used else dict(status='omitted',important=eid in important,reason=omissions[eid])
                    for eid in evidence}
    abstract = render_claims(draft['abstract'], evidence, zh)
    candidate = dict(abstract=abstract,units=units,paragraphs=paragraphs,notes=notes,
                     dispositions=dispositions,limitations=draft['limitations'],review=review,references=[])
    return candidate, '\n\n'.join(lines)+'\n'


def validate_candidate(candidate, document, evidence, task):
    fields(candidate, ('units','dispositions','paragraphs','review','limitations','references','notes','abstract'), label='candidate')
    units = {}
    reverse = {eid: set() for eid in evidence}
    for u in sequence(candidate['units'], 'units'):
        fields(u, ('id','statement','evidence_ids','relation'), label='unit')
        uid = u['id']
        require(isinstance(uid, str) and re.fullmatch(r'S[0-9]{3,}', uid) and uid not in units, 'invalid/duplicate unit ID')
        require(nonempty(u['statement']) and nonempty(u['relation']), 'missing unit statement/relation')
        refs = ids(u['evidence_ids'], EID, uid)
        require(refs <= evidence.keys(), 'unknown evidence in ' + uid)
        units[uid] = refs
        for eid in refs:
            reverse[eid].add(uid)
    dispositions = candidate['dispositions']
    require(isinstance(dispositions, dict) and dispositions.keys() == evidence.keys(), 'dispositions must cover exactly all input evidence')
    for eid, d in dispositions.items():
        fields(d, ('status','important'), ('reason',), 'disposition ' + eid)
        require(type(d['important']) is bool, 'importance must be boolean: ' + eid)
        refs = reverse[eid]
        if d['status'] == 'omitted':
            require(not refs and nonempty(d.get('reason')), 'omitted evidence needs reason and no unit: ' + eid)
        else:
            require(d['status'] in {'included','merged'} and refs and 'reason' not in d, 'invalid inclusion disposition: ' + eid)
            if d['status'] == 'merged':
                require(any(len(units[uid]) > 1 for uid in refs), 'merged evidence needs a multi-evidence unit: ' + eid)
    blocks = document['blocks']
    used_units = set()
    seen = set()
    for p in sequence(candidate['paragraphs'], 'paragraphs'):
        fields(p, ('id','unit_ids'), label='paragraph')
        pid = p['id']
        require(isinstance(pid, str) and pid in blocks and pid not in seen, 'unknown/duplicate paragraph')
        refs = ids(p['unit_ids'], r'S[0-9]{3,}', pid)
        require(refs <= units.keys(), 'unknown unit in ' + pid)
        text = '\n'.join(block_lines(blocks[pid]))
        reject_manual_citations(CITE.sub('', text), pid)
        groups=block_claim_groups(blocks[pid],pid)
        require(len(groups)==len(p['unit_ids']), 'one citation cluster required per claim unit: '+pid
                + f" ({len(groups)} clusters, {len(p['unit_ids'])} units)")
        for uid,cited in zip(p['unit_ids'],groups):
            require(set(cited)==units[uid], 'citation cluster/claim mismatch: '+pid)
            check_claim_group(cited,evidence,pid)
        # Catch malformed bracket-style references as well as valid-looking unknown IDs.
        require(not re.search(r'\[\^?E[0-9A-Fa-f][^\]\n]*\]', CITE.sub('', text)), 'malformed evidence citation: ' + pid)
        seen.add(pid)
        used_units.update(refs)
    require(seen == blocks.keys() and used_units == units.keys(), 'unmapped paragraph or unused unit')
    require(list(blocks) == [p['id'] for p in candidate['paragraphs']], 'paragraph order mismatch')
    # A no-evidence/no-inclusion result is explicit, not a fabricated factual paragraph.
    review = candidate['review']
    validate_review(review)
    strings(candidate['limitations'], 'limitations', allow_empty=True)
    included = {eid for eid, d in dispositions.items() if d['status'] != 'omitted'}
    try:
        validate_abstract(candidate['abstract'], included, evidence)
    except ValueError as exc:
        raise InvalidAbstract(str(exc)) from exc
    important={eid for eid,d in dispositions.items() if d['important']}
    require(not important or bool(important & included), 'all important evidence omitted; revise task scope or candidate')
    tree = document['tree']
    validate_publication(candidate, document['text'], evidence, included)
    metric = 'han_characters' if task['language'].lower().startswith('zh') else 'words'
    count = count_length('\n'.join(line for b in blocks.values() for line in block_lines(b)), metric)
    omitted = {eid for eid, d in dispositions.items() if d['status'] == 'omitted'}
    return {'body_length': {'metric': metric, 'count': count}, 'evidence_count': len(evidence),
            'disposition_count': len(dispositions), 'disposition_coverage': 1.0 if evidence else None,
            'important_count': len(important), 'important_included_count': len(important - omitted),
            'important_inclusion_rate': len(important - omitted) / len(important) if important else None,
            'omitted_count': len(omitted), 'paragraph_count': len(blocks), 'unit_count': len(units),
            'abstract_length': {'metric': metric, 'count': count_length(candidate['abstract'],metric)},
            'logic_node_count': len(tree)}


def validate_publication(candidate, markdown, evidence, included):
    mapped = set()
    identities = set()
    urls=set()
    for r in sequence(candidate['references'], 'references'):
        fields(r, ('author','date','title','provenance','evidence_ids'), ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'), 'reference')
        for key in ('author','date','title'):
            require(r[key] is None or nonempty(r[key]), 'invalid reference ' + key)
        for key in ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'):
            require(key not in r or nonempty(r[key]), 'invalid optional reference ' + key)
        require(not any(re.search(r'\[!N|\[E[0-9a-f]{24}\]|\*\*', v) for k, v in r.items() if isinstance(v, str) and k not in {'url','provenance'}), 'reserved inline marker in bibliography metadata')
        require(nonempty(r['provenance']), 'reference metadata provenance required')
        require(r['title'] or r.get('description'), 'missing title requires factual bracketed description')
        require(not r.get('short_author') or r['author'], 'short author requires known author')
        kind = r.get('type', 'report')
        require(kind in {'report','book','journal_article','chapter','webpage'}, 'unsupported reference type')
        allowed = {'report':{'edition'},'book':{'edition'},'journal_article':{'container','volume','issue','pages'},'chapter':{'container','editors','pages','edition'},'webpage':set()}[kind]
        require(set(r) & {'container','volume','issue','pages','editors','edition'} <= allowed, 'metadata fields incompatible with reference type')
        if kind in {'journal_article','chapter'}:
            require(nonempty(r.get('container')), 'container title required for journal/chapter')
        if kind == 'chapter':
            require(nonempty(r.get('editors')), 'chapter editor(s) required')
        d = r['date']
        if d:
            require(re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', d), 'invalid publication date')
            date.fromisoformat(d + ('-01-01' if len(d)==4 else '-01' if len(d)==7 else ''))
        if r.get('url'):
            u = urlsplit(r['url'])
            require(u.scheme in {'http','https'} and u.netloc and not u.username and not u.password and not any(c.isspace() for c in r['url']), 'unsafe bibliography URL')
            url_id=u._replace(fragment='').geturl()
            require(url_id not in urls, 'duplicate bibliography URL; merge evidence IDs')
            urls.add(url_id)
        refs = ids(r['evidence_ids'], EID, 'reference evidence')
        require(refs <= included and not refs & mapped, 'reference evidence must map once to an included evidence ID')
        mapped.update(refs)
        for eid in refs:
            known = evidence[eid].get('publication_date')
            if known and re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', known):
                require(d and (d.startswith(known) or known.startswith(d)), 'reference date conflicts with evidence: ' + eid)
        normalized=lambda v: re.sub(r'\s+','',v or '').strip('《》').casefold()
        ident = (normalized(r.get('author')),normalized(r.get('title') or r.get('description')),r.get('date'),normalized(r.get('container')),r.get('volume'),r.get('issue'),r.get('pages'),r.get('edition'))
        require(ident not in identities, 'duplicate bibliography work; merge evidence IDs')
        identities.add(ident)
    require(mapped == included, 'bibliography must cover all and only included evidence')
    notes = {}
    for n in sequence(candidate['notes'], 'notes'):
        fields(n, ('id','text'), label='note')
        require(isinstance(n['id'], str) and re.fullmatch(r'N[0-9]{3,}', n['id']) and n['id'] not in notes and nonempty(n['text']), 'invalid note')
        require(not CITE.search(n['text']) and not NOTE.search(n['text']), 'notes cannot hide unmapped evidence or nest notes')
        notes[n['id']] = n['text']
    markers = NOTE.findall(markdown)
    require(len(markers) == len(set(markers)) and set(markers) == notes.keys(), 'note markers must match notes one-to-one')
    require('[!N' not in NOTE.sub('', markdown), 'malformed note marker')
    # Candidate is plain Markdown; generated links are exclusively owned by the renderer.
    require(not re.search(r'\]\s*\(|\[\^|<[^\n]*>', MARKER.sub('', markdown)), 'candidate links, footnotes or HTML are not allowed')


def render_publication(candidate, document, evidence, task, snapshot):
    """Render reference-level links from evidence IDs; preserve the evidence chain in JSON."""
    zh = task['language'].lower().startswith('zh')
    refs = sorted(candidate['references'], key=lambda r: ((r['author'] or r['title'] or r.get('description','')).casefold(), r['date'] or '', (r['title'] or r.get('description','')).casefold()))
    by_eid = {}
    groups = {}
    for r in refs:
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        groups.setdefault(key, []).append(r)
    def suffix(i):
        out = ''
        while i >= 0:
            out = chr(97+i%26)+out
            i = i//26-1
        return out
    published = []
    positions={id(r):i for group in groups.values() for i,r in enumerate(group)}
    for i, r in enumerate(refs, 1):
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        siblings = groups[key]
        year = key[1] + (('-' if key[1]=='n.d.' else '') + suffix(positions[id(r)]) if len(siblings)>1 else '')
        item = {**r, 'number':i, 'anchor':f'ref-{i}', 'citation_year':year, 'citation_author':r.get('short_author') or key[0]}
        published.append(item)
        for eid in r['evidence_ids']:
            by_eid[eid] = item
    notes = {n['id']: n['text'] for n in candidate['notes']}
    note_order = NOTE.findall(document['text'])
    notices = list(candidate['limitations'])
    if snapshot['retrieval_status']=='blocked':
        notices.insert(0, '上游检索未完成，本文仅为部分材料。' if zh else 'Upstream retrieval is blocked; this is a partial synthesis.')
        notices.extend(snapshot['issues']+snapshot['report_issues'])
    elif snapshot['retrieval_status']=='provisional':
        notices.append('上游检索复查为暂定结果，未进行独立复查。' if zh else 'Upstream review is provisional, not independent.')
    if candidate['review']['method'] == 'same_context':
        notices.append('综合复查在同一上下文完成，尚未独立复查。' if zh else 'Synthesis was reviewed in the same context, not independently.')
    if not candidate['units']:
        notices.append('未纳入有效证据，不能据此断言相关事实不存在。' if zh else 'No evidence included; this does not establish absence of facts.')
    notices.append('依据检索快照综合，来源主张未经独立事实核查。' if zh else 'Based on the retrieval snapshot; source claims not independently fact-checked.')
    for eid, d in candidate['dispositions'].items():
        if d['status']=='omitted' and d['important']:
            notices.append(('未纳入重要证据 ' if zh else 'Important omitted evidence ') + eid + ': ' + d['reason'])
    general = ' '.join(dict.fromkeys(notices))
    note_order = ['general'] + note_order
    notes['general'] = general
    note_num = {n:i for i,n in enumerate(note_order,1)}
    def esc(s): return html.escape(str(s), quote=True)
    def note_link(n):
        i = note_num[n]
        label = ('注' if zh else 'n') + str(i)
        return f'<sup><a id="note-back-{i}" href="#note-{i}" title="Note {i}">[{label}]</a></sup>'
    citation_groups = []
    claim_ids={p['id']:p['unit_ids'] for p in candidate['paragraphs']}
    claim_cursor=iter(())
    # One generated token per citation cluster; multiple works refer to the SAME claim.
    def citation(match):
        eids = list(dict.fromkeys(CITE.findall(match.group())))
        rows = sorted({by_eid[e]['number']:by_eid[e] for e in eids}.values(),key=lambda r:r['number'])
        j = len(citation_groups)+1
        citation_groups.append({'id':f'C{j:03}', 'paragraph_id':current, 'unit_id':next(claim_cursor), 'evidence_ids':eids,'reference_numbers':[r['number'] for r in rows]})
        if len(rows)==1:
            r=rows[0]
            return f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">（{esc(r["citation_author"])}, {esc(r["citation_year"])}）</a>' if zh else f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">({esc(r["citation_author"])}, {esc(r["citation_year"])})</a>'
        names = {r['citation_author'] for r in rows}
        name = by_eid[eids[0]]['citation_author'] + (('等' if zh else ' et al.') if len(names)>1 else '')
        nums = ', '.join(f'<a href="#{r["anchor"]}">{r["number"]}</a>' for r in rows)
        label = f'（{esc(name)}）' if zh else f'({esc(name)})'
        return f'<span class="citation" id="cite-{j}">{label}<sup>[{nums}]</sup></span>'
    current = None
    tree = document['tree']
    md_lines, html_lines = [], []
    def inline(line):
        # Interpret only original input tokens; never reprocess generated HTML.
        parts, end = [], 0
        for match in INLINE.finditer(line):
            parts.append(esc(line[end:match.start()]))
            if match[1]:
                parts.append(note_link(match[1]))
            elif match[2]:
                parts.append('<strong>' + inline(match[2]) + '</strong>')
            else:
                parts.append(citation(match))
            end = match.end()
        parts.append(esc(line[end:]))
        return ''.join(parts)

    for kind, value in document['order']:
        if kind == 'heading':
            current = None
            level, content = value['level'], esc(value['title'])
            if level == 1:
                content += note_link('general')
            anchor = '<a id="'+value['id']+'"></a>'
            md_lines.extend([anchor, '', '#'*level+' '+content, ''])
            html_lines.append(anchor+f'<h{level}>{content}</h{level}>')
            if level == 1:
                # Abstract's validated evidence IDs remain in candidate/JSON only.
                abstract_title = '摘要' if zh else 'Abstract'
                abstract = CITE.sub('', candidate['abstract']) or ('本次未纳入有效证据，无法形成实质性综合摘要。' if zh else 'No evidence was included; a substantive abstract cannot be produced.')
                abstract_html = esc(abstract)
                md_lines.extend(['---', '', '**'+abstract_title+'**', '', ('\u3000\u3000' if zh else '')+abstract_html, '', '---', ''])
                html_lines.append('<section class="abstract"><h2>'+abstract_title+'</h2><p>'+abstract_html+'</p></section>')
                diagram_md, diagram_html = render_logic_tree(tree, zh)
                md_lines.extend(diagram_md + ['', '---', ''])
                html_lines.append(diagram_html)
            continue
        current = value
        claim_cursor=iter(claim_ids[current])
        block = document['blocks'][current]
        # Parse once, render each citation once, share rendered cells/items across formats.
        md_lines.append(f'<!-- {current} -->')
        if block['kind'] == 'table':
            rows = [[inline(cell) for cell in row] for row in block['rows']]
            def cells(row, tag):
                return '<tr>'+''.join(f'<{tag}>{v}</{tag}>' for v in row)+'</tr>'
            html_lines.append('<table><thead>'+cells(rows[0],'th')+'</thead><tbody>'+''.join(cells(row,'td') for row in rows[2:])+'</tbody></table>')
            lines = ['| ' + ' | '.join(row) + ' |' for row in rows]
        elif block['kind'] in {'ol', 'ul'}:
            tag = block['kind']
            items = [(mark, inline(text)) for mark, text in block['items']]
            html_lines.append(f'<{tag}>'+''.join('<li>'+text+'</li>' for _,text in items)+f'</{tag}>')
            lines = [mark + ' ' + text for mark,text in items]
        else:
            lines = [inline(line) for line in block['lines']]
            lines[0] = lines[0].lstrip(' \t\u3000') if zh else lines[0]
            html_lines.append('<p class="body-paragraph">'+'<br>'.join(lines)+'</p>')
            if zh:
                lines[0] = '\u3000\u3000' + lines[0]
        md_lines.extend(lines + [''])
    note_heading='附注' if zh else 'Notes'
    ref_heading='参考文献' if zh else 'References'
    md_lines.extend(['','## '+note_heading,''])
    html_lines.append(f'<section class="notes"><h2>{note_heading}</h2>')
    for n in note_order:
        i=note_num[n]
        label = ('注' if zh else 'n') + str(i)
        line=f'<p id="note-{i}"><sup>[{label}]</sup> {esc(notes[n])} <a href="#note-back-{i}" aria-label="Back">↩</a></p>'
        md_lines.append(line); html_lines.append(line)
    html_lines.append('</section>')
    md_lines.extend(['','## '+ref_heading,''])
    html_lines.append(f'<section class="references"><h2>{ref_heading}</h2>')
    for r in published:
        # APA-style report entries, known fields only. Missing title uses bracket description, not a fabricated title.
        kind = r.get('type','report')
        title = (esc(r['title']) if kind in {'journal_article','chapter'} else f'<i>{esc(r["title"])}</i>') if r['title'] else f'[{esc(r["description"])}]'
        if r.get('edition') and kind != 'chapter': title+=' ('+esc(r['edition'])+')'
        d=r['date']; year=r['citation_year']
        when=year
        if d and len(d)>4 and kind in {'report','webpage'}:
            dt=date.fromisoformat(d+('-01' if len(d)==7 else ''))
            when=year+', '+dt.strftime('%B')+(f' {dt.day}' if len(d)==10 else '')
        if r['author']: entry=f'{esc(r["author"])}. ({esc(when)}). {title}.'
        else: entry=f'{title}. ({esc(when)}).'
        if kind == 'journal_article':
            entry+=' <i>'+esc(r['container'])+'</i>'
            if r.get('volume'): entry+=', <i>'+esc(r['volume'])+'</i>'
            if r.get('issue'): entry+='('+esc(r['issue'])+')'
            if r.get('pages'): entry+=', '+esc(r['pages'])
            entry+='.'
        elif kind == 'chapter':
            entry+=' In '+esc(r['editors'])+', <i>'+esc(r['container'])+'</i>'
            extras=([r['edition']] if r.get('edition') else [])+(['pp. '+r['pages']] if r.get('pages') else [])
            if extras: entry+=' ('+esc(', '.join(extras))+')'
            entry+='.'
        if kind!='journal_article' and r.get('publisher') and r['publisher']!=r['author']: entry+=' '+esc(r['publisher'])+'.'
        if r.get('url'): entry+=f' <a href="{esc(r["url"])}">{esc(r["url"])}</a>'
        line=f'<p id="{r["anchor"]}" class="reference"><span class="refnum">[{r["number"]}]</span> {entry}</p>'
        md_lines.append(line); html_lines.append(line)
        # Provenance and exact quote/location remain available without cluttering the reference line.
        detail='<details><summary>'+('来源定位与原始证据' if zh else 'Source locations and evidence')+'</summary><p>'+esc(r['provenance'])+'</p><ul>'
        for eid in r['evidence_ids']:
            e=evidence[eid]; detail+=f'<li><code>{esc(eid)}</code> · {esc(e["source"])} · {esc(e["location"])}<br>{esc(e["quote"])}</li>'
        detail+='</ul></details>'
        html_lines.append(detail)
    if not published:
        line='本次无引用文献。' if zh else 'No references cited.'
        md_lines.append(line); html_lines.append('<p>'+line+'</p>')
    html_lines.append('</section>')
    css='''body{font:17px/1.85 system-ui,"Noto Sans CJK SC",sans-serif;color:#20252b;max-width:850px;margin:48px auto;padding:0 24px}h1{font-size:1.9em;line-height:1.4}h2{font-size:1.3em;margin-top:1.8em}h3{font-size:1.13em;margin-top:1.45em}h4{font-size:1.02em;margin-top:1.2em}h2,h3,h4{line-height:1.5;margin-bottom:.65em}p{margin:0 0 1.1em}html:lang(zh) p.body-paragraph{text-indent:2em}a{color:#245d88;text-decoration:none}a:hover{text-decoration:underline}sup{font-size:.72em}section.notes,section.references{border-top:1px solid #d4d9df;margin-top:2em;font-size:.88em}.reference{padding-left:2em;text-indent:-2em;overflow-wrap:anywhere}.refnum{color:#66717d}details{font-size:.85em;color:#52606b;margin:-.7em 0 1.2em 2em}summary{cursor:pointer}li{overflow-wrap:anywhere}:target{background:#fff1bf;scroll-margin-top:20px}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:6px} @media print{body{margin:0;max-width:none}details{display:none}}'''
    css += ' .abstract{padding:1em 0 1.2em;border-top:1px solid #d4d9df;margin:1.5em 0 0}.abstract h2{font-size:1.05em;margin:0 0 .55em}.abstract p{margin:0}html:lang(zh) .abstract p{text-indent:2em}.logic-map{margin:0 0 2em;padding:1.2em 0;border-block:1px solid #d4d9df}.logic-map h2{margin:0 0 .3em}.logic-caption{color:#52606b;font-size:.82em}.logic-tree{font-size:.89em;line-height:1.55}.logic-root,.logic-node{border:1px solid #c4ced9;background:white;border-radius:6px;padding:.65em .8em;overflow-wrap:anywhere}.logic-root{background:#e5edf6;border-color:#97b0c8;font-weight:650;text-align:center}.logic-tree a{color:#223b54;display:block}.logic-tree ul{list-style:none;margin:0;padding:0 0 0 1.15em}.logic-tree li{position:relative;padding:.65em 0 0 1em;border-left:1.5px solid #95a9bd}.logic-tree li::before{content:"";position:absolute;left:0;top:1.65em;width:1em;border-top:1.5px solid #95a9bd}.logic-tree li:last-child{border-left:0}.logic-tree li:last-child::after{content:"";position:absolute;left:0;top:0;height:1.65em;border-left:1.5px solid #95a9bd}.logic-tree>ul>li>.logic-node{background:#edf2f7;font-weight:600}.logic-tree>ul>li>ul>li>.logic-node{font-weight:500}.logic-tree>ul>li>ul>li>ul>li>.logic-node{font-size:.94em}.logic-node:hover,.logic-root:hover{border-color:#245d88}.logic-tree li{overflow-wrap:break-word} @media print{.logic-node,.logic-root{break-inside:avoid}}'
    page=f'<!doctype html><html lang="{esc(task["language"])}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(task["objective"])}</title><style>{css}</style></head><body>'+ '\n'.join(html_lines)+'</body></html>\n'
    return '\n'.join(md_lines)+'\n', page, {'references':published,'citation_groups':citation_groups,'notes':[{'number':note_num[n],'id':n,'text':notes[n]} for n in note_order], 'logic_tree':tree}


def finish(project, run):
    final, work = run_paths(project, run, 'synthesize')
    require(not final.exists() and work.is_dir(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    require(request.get('schema_version') == SCHEMA and request.get('skill_version') == VERSION and request.get('run') == run, 'unsupported/mismatched prepared run')
    task = task_config(request['task'])
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(snapshot == request['input'], 'upstream changed since prepare; create new run')
    information.validate_context(request.get('verification', {}), evidence)
    if request.get('increments') and request['increments'] != increments.context(project, request['input']['retrieve_run'], evidence):
        raise ValueError('frozen increment context changed')
    candidate = decode(read_bytes(work / 'candidate.json'))
    markdown = read_bytes(work / 'candidate.md').decode('utf-8')
    document = parse_document(markdown, zh=task['language'].lower().startswith('zh'))
    stats = validate_candidate(candidate, document, evidence, task)
    synthesis_status = 'passed' if candidate['review']['method'] == 'independent_context' else 'provisional'
    status = min((snapshot['retrieval_status'], synthesis_status), key=('blocked', 'provisional', 'passed').index)
    md, page, publication = render_publication(candidate, document, evidence, task, snapshot)
    output = md.encode('utf-8')
    page = page.encode('utf-8')
    result = {**request, **{k: candidate[k] for k in ('abstract','units','dispositions','paragraphs','review','limitations')},
              'publication': publication, 'audit': {'status': status, 'synthesis_status': synthesis_status,
              'structural_status': 'passed', 'semantic_review': 'host_reported', 'source_truth': 'unverified',
              **stats, 'markdown_hash': digest(output), 'html_hash': digest(page)}}
    # Single writer. Publish all three files together by renaming a new directory on the same filesystem.
    with tempfile.TemporaryDirectory(prefix='.publish-', dir=final.parent) as tmp:
        publish = Path(tmp) / 'result'
        publish.mkdir()
        (publish / 'synthesis.md').write_bytes(output)
        (publish / 'synthesis.html').write_bytes(page)
        write_json(publish / 'synthesis.json', sealed(result))
        require(not final.exists(), 'output already exists')
        publish.rename(final)
    # Keep non-final working records only on failure. Never delete arbitrary user files.
    cleanup_errors = []
    for name in ('request.json','candidate.json','candidate.md'):
        try:
            (work / name).unlink()
        except OSError as exc:
            cleanup_errors.append(str(exc))
    try:
        work.rmdir()
    except OSError as exc:
        cleanup_errors.append(str(exc))
    return {'status': status, 'output': str(final), **result['audit'], 'cleanup_warnings': cleanup_errors}


def reuse(project, retrieve_run, run, task):
    """Check one existing publication against the requested snapshot; never write or relabel it."""
    return _reuse(project, retrieve_run, run, task)


def _reuse(project, retrieve_run, run, task, *, verified=None, historical=False):
    folder, _ = run_paths(project, run, 'synthesize')
    result = unseal(decode(read_bytes(folder / 'synthesis.json')))
    require(result.get('schema_version') == SCHEMA and result.get('skill_version') == VERSION and result.get('run') == run, 'unsupported/mismatched published run')
    require({p.name for p in folder.iterdir()}=={'synthesis.json','synthesis.md','synthesis.html'}, 'unexpected/missing publication files')
    for entry in folder.iterdir(): require(safe_path(entry).is_file(), 'invalid publication file')
    original = result['input']['retrieve_run']
    origin_snapshot,evidence = verified if verified is not None and original == retrieve_run else upstream(project,original)
    require(origin_snapshot==result['input'], 'original upstream changed')
    fields(result, ('schema_version','skill_version','run','input','task','abstract','units','dispositions','paragraphs','review','limitations','publication','audit'), ('verification','increments'), label='publication')
    information.validate_context(result.get('verification', {}), evidence)
    if result.get('increments') and result['increments'] != increments.context(project, original, evidence):
        raise ValueError('frozen increment context changed')
    require(isinstance(result['dispositions'],dict) and set(result['dispositions'])==set(evidence), 'published disposition coverage mismatch')
    audit = result['audit']
    validate_review(result['review'])
    review = result['review']['method']
    stage = 'passed' if review == 'independent_context' else 'provisional'
    status = min((origin_snapshot['retrieval_status'], stage), key=('blocked','provisional','passed').index)
    require(audit.get('status') == status and audit.get('synthesis_status') == stage and audit.get('structural_status') == 'passed' and audit.get('source_truth') == 'unverified', 'invalid published audit')
    for name, field in (('synthesis.md','markdown_hash'), ('synthesis.html','html_hash')):
        require(digest(read_bytes(folder / name)) == audit[field], 'published output hash mismatch: ' + name)
    task=task_config(task)
    snapshot=origin_snapshot if original==retrieve_run else (verified[0] if verified is not None else upstream(project,retrieve_run)[0])
    if task != result['task']: return {'status':'not_applicable','reason':'task_changed','run':run}
    if snapshot['input_identity']!=result['input']['input_identity']: return {'status':'not_applicable','reason':'input_changed','run':run}
    if not historical and information.verification_context(project, evidence, run=retrieve_run) != result.get('verification', {}):
        return {'status':'not_applicable','reason':'verification_changed','run':run}
    if not historical and increments.context(project, retrieve_run, evidence) != result.get('increments', {}):
        return {'status':'not_applicable','reason':'increments_changed','run':run}
    return {'status': status, 'run': run, 'retrieve_run': original, 'requested_retrieve_run':retrieve_run,'requested_web_captures':snapshot['web_captures'],'output': str(folder)}


def compile_file(project, run, path):
    """Compile a reviewed standalone host draft against the frozen upstream."""
    final, work = run_paths(project, run, 'synthesize')
    require(work.is_dir() and not final.exists(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(request['input'] == snapshot, 'upstream changed since prepare')
    obj = decode(read_bytes(Path(path)))
    fields(obj, ('draft','review','references'), label='reviewed draft')
    candidate, markdown = compile_draft(obj['draft'], evidence, request['task'], obj['review'])
    candidate['references'] = obj['references']
    validate_candidate(candidate, parse_document(markdown, zh=request['task']['language'].lower().startswith('zh')),
                       evidence, request['task'])
    write_json(work / 'candidate.json', candidate, overwrite=True)
    atomic(work / 'candidate.md', markdown.encode('utf-8'))
    return {'status':'prepared','work':str(work)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('prepare','compile','finish','reuse'):
        p = sub.add_parser(name)
        p.add_argument('--project', required=True)
        p.add_argument('--run', required=True)
        if name == 'compile':
            p.add_argument('--draft', required=True)
        elif name != 'finish':
            p.add_argument('--retrieve-run', required=True)
            p.add_argument('--task', required=True)
    args = parser.parse_args()
    def operation():
        if args.command == 'finish':
            return finish(args.project,args.run)
        if args.command == 'compile':
            return compile_file(args.project,args.run,args.draft)
        operation = prepare if args.command == 'prepare' else reuse
        return operation(args.project,args.retrieve_run,args.run,decode(read_bytes(Path(args.task))))
    return cli_result(operation)


if __name__ == '__main__':
    sys.exit(main())
, left, re.I):
        direction = 'level'
    else:
        return None
    # A change in the growth rate is distinct from growth of the underlying level.
    rate = bool(re.search(r'增速|增长率|变化率|\bgrowth rate\b|\brate of growth\b', left, re.I))
    sign = normalize_number(literal)[:1]
    if direction == 'up' and sign == '-' or direction == 'down' and sign == '+':
        return None
    return direction, rate


def check_claim_group(cited,evidence,label):
    numeric = [evidence[e] for e in cited if evidence[e].get('value') is not None]
    quantitative={tuple(atom.get(k) for k in ('indicator','geography','reference_period','value','unit','basis','qualifier','information_type','information_subtype')) for atom in numeric}
    require(len(quantitative)<=1, 'citation cluster combines distinct quantitative claims: ' + label
            + ' (' + ', '.join(cited) + ')')
    if len(numeric) > 1:
        meanings = {numeric_meaning(atom) for atom in numeric}
        require(None not in meanings and len(meanings)==1,
                'citation cluster combines uncertain or different numeric direction/type: ' + label
                + ' (' + ', '.join(cited) + ')')



# The model supplies each substantive claim once; numbering and citations are derived.
def draft_text(value, label):
    require(nonempty(value) and '\n' not in value and '\r' not in value and
            not re.search(r'<!--|-->|[\[\]<>|]|^#', value), 'invalid plain text: ' + label)
    return value.strip()


def render_claims(claims, evidence, zh, *, add_unit=None):
    parts = []
    for claim in sequence(claims, 'claims'):
        fields(claim, ('text','evidence_ids') if add_unit is None else ('text','evidence_ids','relation'),
               () if add_unit is None else ('note',), label='claim')
        statement = draft_text(claim['text'], 'claim')
        text = statement.rstrip('。！？；;!?.，,：:').rstrip()
        require(substantive(text), 'empty claim')
        refs = ids(claim['evidence_ids'], EID, 'claim')
        require(refs <= evidence.keys(), 'unknown claim evidence')
        marker = add_unit(claim, statement) if add_unit is not None else ''
        parts.append(text + ''.join('[' + eid + ']' for eid in claim['evidence_ids']) + marker)
    if not parts:
        return ''
    return ('；' if zh else '; ').join(parts) + ('。' if zh else '.')


def compile_block(block, evidence, zh, units, notes, *, unit_offset=0, note_offset=0):
    """Create a single mapped block; each claim is used exactly once."""
    kind = block.get('kind') if isinstance(block, dict) else None
    def add_unit(claim, text):
        uid = f'S{unit_offset + len(units)+1:03}'
        units.append(dict(id=uid, statement=text, evidence_ids=claim['evidence_ids'],
                          relation=draft_text(claim['relation'], 'relation')))
        if 'note' not in claim:
            return ''
        nid = f'N{note_offset + len(notes)+1:03}'
        notes.append(dict(id=nid, text=draft_text(claim['note'], 'note')))
        return '[!' + nid + ']'

    def render(claims):
        value = render_claims(claims, evidence, zh, add_unit=add_unit)
        require(bool(value), 'body block needs a claim')
        return value

    if kind == 'paragraph':
        fields(block, ('kind','claims'), label='paragraph')
        return render(block['claims'])
    if kind in {'ul','ol'}:
        fields(block, ('kind','items'), label='list')
        return '\n'.join(('- ' if kind == 'ul' else f'{i}. ') + render(item)
                         for i,item in enumerate(sequence(block['items'],'items'),1))
    if kind == 'table':
        fields(block, ('kind','headers','rows'), label='table')
        headers = [draft_text(v,'table header') for v in sequence(block['headers'],'headers')]
        require(bool(headers), 'table needs headers')
        rows = [headers, ['---']*len(headers)]
        for row in sequence(block['rows'],'rows'):
            require(isinstance(row,list) and len(row)==len(headers), 'table column count mismatch')
            rows.append([draft_text(cell,'table label') if isinstance(cell,str) else render(cell)
                         for cell in row])
        return '\n'.join('| ' + ' | '.join(row) + ' |' for row in rows)
    raise ValueError('invalid draft block kind')


def compile_draft(draft, evidence, task, review):
    fields(draft, ('title','blocks','abstract','important_evidence','omissions','limitations'), label='draft')
    zh = task['language'].lower().startswith('zh')
    title = draft_text(draft['title'],'title')
    lines, units, paragraphs, notes = ['# ' + title], [], [], []
    counts = [0,0,0]
    for block in sequence(draft['blocks'],'blocks'):
        if isinstance(block,dict) and block.get('kind') == 'heading':
            fields(block, ('kind','level','title'), label='heading')
            level = block['level']
            require(type(level) is int and 2<=level<=4, 'invalid heading level')
            text = draft_text(block['title'],'heading')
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
    used = {}
    for unit in units:
        for eid in unit['evidence_ids']:
            used[eid] = max(used.get(eid,0),len(unit['evidence_ids']))
    important = set(strings(draft['important_evidence'],'important evidence',allow_empty=True))
    require(important <= evidence.keys(), 'unknown important evidence')
    omissions = draft['omissions']
    require(isinstance(omissions,dict) and set(omissions)==set(evidence)-set(used) and
            all(nonempty(v) for v in omissions.values()), 'omissions must explain every unused evidence ID')
    dispositions = {eid: dict(status='merged' if used[eid]>1 else 'included',important=eid in important)
                    if eid in used else dict(status='omitted',important=eid in important,reason=omissions[eid])
                    for eid in evidence}
    abstract = render_claims(draft['abstract'], evidence, zh)
    candidate = dict(abstract=abstract,units=units,paragraphs=paragraphs,notes=notes,
                     dispositions=dispositions,limitations=draft['limitations'],review=review,references=[])
    return candidate, '\n\n'.join(lines)+'\n'


def validate_candidate(candidate, document, evidence, task):
    fields(candidate, ('units','dispositions','paragraphs','review','limitations','references','notes','abstract'), label='candidate')
    units = {}
    reverse = {eid: set() for eid in evidence}
    for u in sequence(candidate['units'], 'units'):
        fields(u, ('id','statement','evidence_ids','relation'), label='unit')
        uid = u['id']
        require(isinstance(uid, str) and re.fullmatch(r'S[0-9]{3,}', uid) and uid not in units, 'invalid/duplicate unit ID')
        require(nonempty(u['statement']) and nonempty(u['relation']), 'missing unit statement/relation')
        refs = ids(u['evidence_ids'], EID, uid)
        require(refs <= evidence.keys(), 'unknown evidence in ' + uid)
        units[uid] = refs
        for eid in refs:
            reverse[eid].add(uid)
    dispositions = candidate['dispositions']
    require(isinstance(dispositions, dict) and dispositions.keys() == evidence.keys(), 'dispositions must cover exactly all input evidence')
    for eid, d in dispositions.items():
        fields(d, ('status','important'), ('reason',), 'disposition ' + eid)
        require(type(d['important']) is bool, 'importance must be boolean: ' + eid)
        refs = reverse[eid]
        if d['status'] == 'omitted':
            require(not refs and nonempty(d.get('reason')), 'omitted evidence needs reason and no unit: ' + eid)
        else:
            require(d['status'] in {'included','merged'} and refs and 'reason' not in d, 'invalid inclusion disposition: ' + eid)
            if d['status'] == 'merged':
                require(any(len(units[uid]) > 1 for uid in refs), 'merged evidence needs a multi-evidence unit: ' + eid)
    blocks = document['blocks']
    used_units = set()
    seen = set()
    for p in sequence(candidate['paragraphs'], 'paragraphs'):
        fields(p, ('id','unit_ids'), label='paragraph')
        pid = p['id']
        require(isinstance(pid, str) and pid in blocks and pid not in seen, 'unknown/duplicate paragraph')
        refs = ids(p['unit_ids'], r'S[0-9]{3,}', pid)
        require(refs <= units.keys(), 'unknown unit in ' + pid)
        text = '\n'.join(block_lines(blocks[pid]))
        reject_manual_citations(CITE.sub('', text), pid)
        groups=block_claim_groups(blocks[pid],pid)
        require(len(groups)==len(p['unit_ids']), 'one citation cluster required per claim unit: '+pid
                + f" ({len(groups)} clusters, {len(p['unit_ids'])} units)")
        for uid,cited in zip(p['unit_ids'],groups):
            require(set(cited)==units[uid], 'citation cluster/claim mismatch: '+pid)
            check_claim_group(cited,evidence,pid)
        # Catch malformed bracket-style references as well as valid-looking unknown IDs.
        require(not re.search(r'\[\^?E[0-9A-Fa-f][^\]\n]*\]', CITE.sub('', text)), 'malformed evidence citation: ' + pid)
        seen.add(pid)
        used_units.update(refs)
    require(seen == blocks.keys() and used_units == units.keys(), 'unmapped paragraph or unused unit')
    require(list(blocks) == [p['id'] for p in candidate['paragraphs']], 'paragraph order mismatch')
    # A no-evidence/no-inclusion result is explicit, not a fabricated factual paragraph.
    review = candidate['review']
    validate_review(review)
    strings(candidate['limitations'], 'limitations', allow_empty=True)
    included = {eid for eid, d in dispositions.items() if d['status'] != 'omitted'}
    try:
        validate_abstract(candidate['abstract'], included, evidence)
    except ValueError as exc:
        raise InvalidAbstract(str(exc)) from exc
    important={eid for eid,d in dispositions.items() if d['important']}
    require(not important or bool(important & included), 'all important evidence omitted; revise task scope or candidate')
    tree = document['tree']
    validate_publication(candidate, document['text'], evidence, included)
    metric = 'han_characters' if task['language'].lower().startswith('zh') else 'words'
    count = count_length('\n'.join(line for b in blocks.values() for line in block_lines(b)), metric)
    omitted = {eid for eid, d in dispositions.items() if d['status'] == 'omitted'}
    return {'body_length': {'metric': metric, 'count': count}, 'evidence_count': len(evidence),
            'disposition_count': len(dispositions), 'disposition_coverage': 1.0 if evidence else None,
            'important_count': len(important), 'important_included_count': len(important - omitted),
            'important_inclusion_rate': len(important - omitted) / len(important) if important else None,
            'omitted_count': len(omitted), 'paragraph_count': len(blocks), 'unit_count': len(units),
            'abstract_length': {'metric': metric, 'count': count_length(candidate['abstract'],metric)},
            'logic_node_count': len(tree)}


def validate_publication(candidate, markdown, evidence, included):
    mapped = set()
    identities = set()
    urls=set()
    for r in sequence(candidate['references'], 'references'):
        fields(r, ('author','date','title','provenance','evidence_ids'), ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'), 'reference')
        for key in ('author','date','title'):
            require(r[key] is None or nonempty(r[key]), 'invalid reference ' + key)
        for key in ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'):
            require(key not in r or nonempty(r[key]), 'invalid optional reference ' + key)
        require(not any(re.search(r'\[!N|\[E[0-9a-f]{24}\]|\*\*', v) for k, v in r.items() if isinstance(v, str) and k not in {'url','provenance'}), 'reserved inline marker in bibliography metadata')
        require(nonempty(r['provenance']), 'reference metadata provenance required')
        require(r['title'] or r.get('description'), 'missing title requires factual bracketed description')
        require(not r.get('short_author') or r['author'], 'short author requires known author')
        kind = r.get('type', 'report')
        require(kind in {'report','book','journal_article','chapter','webpage'}, 'unsupported reference type')
        allowed = {'report':{'edition'},'book':{'edition'},'journal_article':{'container','volume','issue','pages'},'chapter':{'container','editors','pages','edition'},'webpage':set()}[kind]
        require(set(r) & {'container','volume','issue','pages','editors','edition'} <= allowed, 'metadata fields incompatible with reference type')
        if kind in {'journal_article','chapter'}:
            require(nonempty(r.get('container')), 'container title required for journal/chapter')
        if kind == 'chapter':
            require(nonempty(r.get('editors')), 'chapter editor(s) required')
        d = r['date']
        if d:
            require(re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', d), 'invalid publication date')
            date.fromisoformat(d + ('-01-01' if len(d)==4 else '-01' if len(d)==7 else ''))
        if r.get('url'):
            u = urlsplit(r['url'])
            require(u.scheme in {'http','https'} and u.netloc and not u.username and not u.password and not any(c.isspace() for c in r['url']), 'unsafe bibliography URL')
            url_id=u._replace(fragment='').geturl()
            require(url_id not in urls, 'duplicate bibliography URL; merge evidence IDs')
            urls.add(url_id)
        refs = ids(r['evidence_ids'], EID, 'reference evidence')
        require(refs <= included and not refs & mapped, 'reference evidence must map once to an included evidence ID')
        mapped.update(refs)
        for eid in refs:
            known = evidence[eid].get('publication_date')
            if known and re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', known):
                require(d and (d.startswith(known) or known.startswith(d)), 'reference date conflicts with evidence: ' + eid)
        normalized=lambda v: re.sub(r'\s+','',v or '').strip('《》').casefold()
        ident = (normalized(r.get('author')),normalized(r.get('title') or r.get('description')),r.get('date'),normalized(r.get('container')),r.get('volume'),r.get('issue'),r.get('pages'),r.get('edition'))
        require(ident not in identities, 'duplicate bibliography work; merge evidence IDs')
        identities.add(ident)
    require(mapped == included, 'bibliography must cover all and only included evidence')
    notes = {}
    for n in sequence(candidate['notes'], 'notes'):
        fields(n, ('id','text'), label='note')
        require(isinstance(n['id'], str) and re.fullmatch(r'N[0-9]{3,}', n['id']) and n['id'] not in notes and nonempty(n['text']), 'invalid note')
        require(not CITE.search(n['text']) and not NOTE.search(n['text']), 'notes cannot hide unmapped evidence or nest notes')
        notes[n['id']] = n['text']
    markers = NOTE.findall(markdown)
    require(len(markers) == len(set(markers)) and set(markers) == notes.keys(), 'note markers must match notes one-to-one')
    require('[!N' not in NOTE.sub('', markdown), 'malformed note marker')
    # Candidate is plain Markdown; generated links are exclusively owned by the renderer.
    require(not re.search(r'\]\s*\(|\[\^|<[^\n]*>', MARKER.sub('', markdown)), 'candidate links, footnotes or HTML are not allowed')


def render_publication(candidate, document, evidence, task, snapshot):
    """Render reference-level links from evidence IDs; preserve the evidence chain in JSON."""
    zh = task['language'].lower().startswith('zh')
    refs = sorted(candidate['references'], key=lambda r: ((r['author'] or r['title'] or r.get('description','')).casefold(), r['date'] or '', (r['title'] or r.get('description','')).casefold()))
    by_eid = {}
    groups = {}
    for r in refs:
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        groups.setdefault(key, []).append(r)
    def suffix(i):
        out = ''
        while i >= 0:
            out = chr(97+i%26)+out
            i = i//26-1
        return out
    published = []
    positions={id(r):i for group in groups.values() for i,r in enumerate(group)}
    for i, r in enumerate(refs, 1):
        key = (r['author'] or r['title'] or r.get('description'), (r['date'] or 'n.d.')[:4])
        siblings = groups[key]
        year = key[1] + (('-' if key[1]=='n.d.' else '') + suffix(positions[id(r)]) if len(siblings)>1 else '')
        item = {**r, 'number':i, 'anchor':f'ref-{i}', 'citation_year':year, 'citation_author':r.get('short_author') or key[0]}
        published.append(item)
        for eid in r['evidence_ids']:
            by_eid[eid] = item
    notes = {n['id']: n['text'] for n in candidate['notes']}
    note_order = NOTE.findall(document['text'])
    notices = list(candidate['limitations'])
    if snapshot['retrieval_status']=='blocked':
        notices.insert(0, '上游检索未完成，本文仅为部分材料。' if zh else 'Upstream retrieval is blocked; this is a partial synthesis.')
        notices.extend(snapshot['issues']+snapshot['report_issues'])
    elif snapshot['retrieval_status']=='provisional':
        notices.append('上游检索复查为暂定结果，未进行独立复查。' if zh else 'Upstream review is provisional, not independent.')
    if candidate['review']['method'] == 'same_context':
        notices.append('综合复查在同一上下文完成，尚未独立复查。' if zh else 'Synthesis was reviewed in the same context, not independently.')
    if not candidate['units']:
        notices.append('未纳入有效证据，不能据此断言相关事实不存在。' if zh else 'No evidence included; this does not establish absence of facts.')
    notices.append('依据检索快照综合，来源主张未经独立事实核查。' if zh else 'Based on the retrieval snapshot; source claims not independently fact-checked.')
    for eid, d in candidate['dispositions'].items():
        if d['status']=='omitted' and d['important']:
            notices.append(('未纳入重要证据 ' if zh else 'Important omitted evidence ') + eid + ': ' + d['reason'])
    general = ' '.join(dict.fromkeys(notices))
    note_order = ['general'] + note_order
    notes['general'] = general
    note_num = {n:i for i,n in enumerate(note_order,1)}
    def esc(s): return html.escape(str(s), quote=True)
    def note_link(n):
        i = note_num[n]
        label = ('注' if zh else 'n') + str(i)
        return f'<sup><a id="note-back-{i}" href="#note-{i}" title="Note {i}">[{label}]</a></sup>'
    citation_groups = []
    claim_ids={p['id']:p['unit_ids'] for p in candidate['paragraphs']}
    claim_cursor=iter(())
    # One generated token per citation cluster; multiple works refer to the SAME claim.
    def citation(match):
        eids = list(dict.fromkeys(CITE.findall(match.group())))
        rows = sorted({by_eid[e]['number']:by_eid[e] for e in eids}.values(),key=lambda r:r['number'])
        j = len(citation_groups)+1
        citation_groups.append({'id':f'C{j:03}', 'paragraph_id':current, 'unit_id':next(claim_cursor), 'evidence_ids':eids,'reference_numbers':[r['number'] for r in rows]})
        if len(rows)==1:
            r=rows[0]
            return f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">（{esc(r["citation_author"])}, {esc(r["citation_year"])}）</a>' if zh else f'<a class="citation" id="cite-{j}" href="#{r["anchor"]}">({esc(r["citation_author"])}, {esc(r["citation_year"])})</a>'
        names = {r['citation_author'] for r in rows}
        name = by_eid[eids[0]]['citation_author'] + (('等' if zh else ' et al.') if len(names)>1 else '')
        nums = ', '.join(f'<a href="#{r["anchor"]}">{r["number"]}</a>' for r in rows)
        label = f'（{esc(name)}）' if zh else f'({esc(name)})'
        return f'<span class="citation" id="cite-{j}">{label}<sup>[{nums}]</sup></span>'
    current = None
    tree = document['tree']
    md_lines, html_lines = [], []
    def inline(line):
        # Interpret only original input tokens; never reprocess generated HTML.
        parts, end = [], 0
        for match in INLINE.finditer(line):
            parts.append(esc(line[end:match.start()]))
            if match[1]:
                parts.append(note_link(match[1]))
            elif match[2]:
                parts.append('<strong>' + inline(match[2]) + '</strong>')
            else:
                parts.append(citation(match))
            end = match.end()
        parts.append(esc(line[end:]))
        return ''.join(parts)

    for kind, value in document['order']:
        if kind == 'heading':
            current = None
            level, content = value['level'], esc(value['title'])
            if level == 1:
                content += note_link('general')
            anchor = '<a id="'+value['id']+'"></a>'
            md_lines.extend([anchor, '', '#'*level+' '+content, ''])
            html_lines.append(anchor+f'<h{level}>{content}</h{level}>')
            if level == 1:
                # Abstract's validated evidence IDs remain in candidate/JSON only.
                abstract_title = '摘要' if zh else 'Abstract'
                abstract = CITE.sub('', candidate['abstract']) or ('本次未纳入有效证据，无法形成实质性综合摘要。' if zh else 'No evidence was included; a substantive abstract cannot be produced.')
                abstract_html = esc(abstract)
                md_lines.extend(['---', '', '**'+abstract_title+'**', '', ('\u3000\u3000' if zh else '')+abstract_html, '', '---', ''])
                html_lines.append('<section class="abstract"><h2>'+abstract_title+'</h2><p>'+abstract_html+'</p></section>')
                diagram_md, diagram_html = render_logic_tree(tree, zh)
                md_lines.extend(diagram_md + ['', '---', ''])
                html_lines.append(diagram_html)
            continue
        current = value
        claim_cursor=iter(claim_ids[current])
        block = document['blocks'][current]
        # Parse once, render each citation once, share rendered cells/items across formats.
        md_lines.append(f'<!-- {current} -->')
        if block['kind'] == 'table':
            rows = [[inline(cell) for cell in row] for row in block['rows']]
            def cells(row, tag):
                return '<tr>'+''.join(f'<{tag}>{v}</{tag}>' for v in row)+'</tr>'
            html_lines.append('<table><thead>'+cells(rows[0],'th')+'</thead><tbody>'+''.join(cells(row,'td') for row in rows[2:])+'</tbody></table>')
            lines = ['| ' + ' | '.join(row) + ' |' for row in rows]
        elif block['kind'] in {'ol', 'ul'}:
            tag = block['kind']
            items = [(mark, inline(text)) for mark, text in block['items']]
            html_lines.append(f'<{tag}>'+''.join('<li>'+text+'</li>' for _,text in items)+f'</{tag}>')
            lines = [mark + ' ' + text for mark,text in items]
        else:
            lines = [inline(line) for line in block['lines']]
            lines[0] = lines[0].lstrip(' \t\u3000') if zh else lines[0]
            html_lines.append('<p class="body-paragraph">'+'<br>'.join(lines)+'</p>')
            if zh:
                lines[0] = '\u3000\u3000' + lines[0]
        md_lines.extend(lines + [''])
    note_heading='附注' if zh else 'Notes'
    ref_heading='参考文献' if zh else 'References'
    md_lines.extend(['','## '+note_heading,''])
    html_lines.append(f'<section class="notes"><h2>{note_heading}</h2>')
    for n in note_order:
        i=note_num[n]
        label = ('注' if zh else 'n') + str(i)
        line=f'<p id="note-{i}"><sup>[{label}]</sup> {esc(notes[n])} <a href="#note-back-{i}" aria-label="Back">↩</a></p>'
        md_lines.append(line); html_lines.append(line)
    html_lines.append('</section>')
    md_lines.extend(['','## '+ref_heading,''])
    html_lines.append(f'<section class="references"><h2>{ref_heading}</h2>')
    for r in published:
        # APA-style report entries, known fields only. Missing title uses bracket description, not a fabricated title.
        kind = r.get('type','report')
        title = (esc(r['title']) if kind in {'journal_article','chapter'} else f'<i>{esc(r["title"])}</i>') if r['title'] else f'[{esc(r["description"])}]'
        if r.get('edition') and kind != 'chapter': title+=' ('+esc(r['edition'])+')'
        d=r['date']; year=r['citation_year']
        when=year
        if d and len(d)>4 and kind in {'report','webpage'}:
            dt=date.fromisoformat(d+('-01' if len(d)==7 else ''))
            when=year+', '+dt.strftime('%B')+(f' {dt.day}' if len(d)==10 else '')
        if r['author']: entry=f'{esc(r["author"])}. ({esc(when)}). {title}.'
        else: entry=f'{title}. ({esc(when)}).'
        if kind == 'journal_article':
            entry+=' <i>'+esc(r['container'])+'</i>'
            if r.get('volume'): entry+=', <i>'+esc(r['volume'])+'</i>'
            if r.get('issue'): entry+='('+esc(r['issue'])+')'
            if r.get('pages'): entry+=', '+esc(r['pages'])
            entry+='.'
        elif kind == 'chapter':
            entry+=' In '+esc(r['editors'])+', <i>'+esc(r['container'])+'</i>'
            extras=([r['edition']] if r.get('edition') else [])+(['pp. '+r['pages']] if r.get('pages') else [])
            if extras: entry+=' ('+esc(', '.join(extras))+')'
            entry+='.'
        if kind!='journal_article' and r.get('publisher') and r['publisher']!=r['author']: entry+=' '+esc(r['publisher'])+'.'
        if r.get('url'): entry+=f' <a href="{esc(r["url"])}">{esc(r["url"])}</a>'
        line=f'<p id="{r["anchor"]}" class="reference"><span class="refnum">[{r["number"]}]</span> {entry}</p>'
        md_lines.append(line); html_lines.append(line)
        # Provenance and exact quote/location remain available without cluttering the reference line.
        detail='<details><summary>'+('来源定位与原始证据' if zh else 'Source locations and evidence')+'</summary><p>'+esc(r['provenance'])+'</p><ul>'
        for eid in r['evidence_ids']:
            e=evidence[eid]; detail+=f'<li><code>{esc(eid)}</code> · {esc(e["source"])} · {esc(e["location"])}<br>{esc(e["quote"])}</li>'
        detail+='</ul></details>'
        html_lines.append(detail)
    if not published:
        line='本次无引用文献。' if zh else 'No references cited.'
        md_lines.append(line); html_lines.append('<p>'+line+'</p>')
    html_lines.append('</section>')
    css='''body{font:17px/1.85 system-ui,"Noto Sans CJK SC",sans-serif;color:#20252b;max-width:850px;margin:48px auto;padding:0 24px}h1{font-size:1.9em;line-height:1.4}h2{font-size:1.3em;margin-top:1.8em}h3{font-size:1.13em;margin-top:1.45em}h4{font-size:1.02em;margin-top:1.2em}h2,h3,h4{line-height:1.5;margin-bottom:.65em}p{margin:0 0 1.1em}html:lang(zh) p.body-paragraph{text-indent:2em}a{color:#245d88;text-decoration:none}a:hover{text-decoration:underline}sup{font-size:.72em}section.notes,section.references{border-top:1px solid #d4d9df;margin-top:2em;font-size:.88em}.reference{padding-left:2em;text-indent:-2em;overflow-wrap:anywhere}.refnum{color:#66717d}details{font-size:.85em;color:#52606b;margin:-.7em 0 1.2em 2em}summary{cursor:pointer}li{overflow-wrap:anywhere}:target{background:#fff1bf;scroll-margin-top:20px}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:6px} @media print{body{margin:0;max-width:none}details{display:none}}'''
    css += ' .abstract{padding:1em 0 1.2em;border-top:1px solid #d4d9df;margin:1.5em 0 0}.abstract h2{font-size:1.05em;margin:0 0 .55em}.abstract p{margin:0}html:lang(zh) .abstract p{text-indent:2em}.logic-map{margin:0 0 2em;padding:1.2em 0;border-block:1px solid #d4d9df}.logic-map h2{margin:0 0 .3em}.logic-caption{color:#52606b;font-size:.82em}.logic-tree{font-size:.89em;line-height:1.55}.logic-root,.logic-node{border:1px solid #c4ced9;background:white;border-radius:6px;padding:.65em .8em;overflow-wrap:anywhere}.logic-root{background:#e5edf6;border-color:#97b0c8;font-weight:650;text-align:center}.logic-tree a{color:#223b54;display:block}.logic-tree ul{list-style:none;margin:0;padding:0 0 0 1.15em}.logic-tree li{position:relative;padding:.65em 0 0 1em;border-left:1.5px solid #95a9bd}.logic-tree li::before{content:"";position:absolute;left:0;top:1.65em;width:1em;border-top:1.5px solid #95a9bd}.logic-tree li:last-child{border-left:0}.logic-tree li:last-child::after{content:"";position:absolute;left:0;top:0;height:1.65em;border-left:1.5px solid #95a9bd}.logic-tree>ul>li>.logic-node{background:#edf2f7;font-weight:600}.logic-tree>ul>li>ul>li>.logic-node{font-weight:500}.logic-tree>ul>li>ul>li>ul>li>.logic-node{font-size:.94em}.logic-node:hover,.logic-root:hover{border-color:#245d88}.logic-tree li{overflow-wrap:break-word} @media print{.logic-node,.logic-root{break-inside:avoid}}'
    page=f'<!doctype html><html lang="{esc(task["language"])}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(task["objective"])}</title><style>{css}</style></head><body>'+ '\n'.join(html_lines)+'</body></html>\n'
    return '\n'.join(md_lines)+'\n', page, {'references':published,'citation_groups':citation_groups,'notes':[{'number':note_num[n],'id':n,'text':notes[n]} for n in note_order], 'logic_tree':tree}


def finish(project, run):
    final, work = run_paths(project, run, 'synthesize')
    require(not final.exists() and work.is_dir(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    require(request.get('schema_version') == SCHEMA and request.get('skill_version') == VERSION and request.get('run') == run, 'unsupported/mismatched prepared run')
    task = task_config(request['task'])
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(snapshot == request['input'], 'upstream changed since prepare; create new run')
    information.validate_context(request.get('verification', {}), evidence)
    if request.get('increments') and request['increments'] != increments.context(project, request['input']['retrieve_run'], evidence):
        raise ValueError('frozen increment context changed')
    candidate = decode(read_bytes(work / 'candidate.json'))
    markdown = read_bytes(work / 'candidate.md').decode('utf-8')
    document = parse_document(markdown, zh=task['language'].lower().startswith('zh'))
    stats = validate_candidate(candidate, document, evidence, task)
    synthesis_status = 'passed' if candidate['review']['method'] == 'independent_context' else 'provisional'
    status = min((snapshot['retrieval_status'], synthesis_status), key=('blocked', 'provisional', 'passed').index)
    md, page, publication = render_publication(candidate, document, evidence, task, snapshot)
    output = md.encode('utf-8')
    page = page.encode('utf-8')
    result = {**request, **{k: candidate[k] for k in ('abstract','units','dispositions','paragraphs','review','limitations')},
              'publication': publication, 'audit': {'status': status, 'synthesis_status': synthesis_status,
              'structural_status': 'passed', 'semantic_review': 'host_reported', 'source_truth': 'unverified',
              **stats, 'markdown_hash': digest(output), 'html_hash': digest(page)}}
    # Single writer. Publish all three files together by renaming a new directory on the same filesystem.
    with tempfile.TemporaryDirectory(prefix='.publish-', dir=final.parent) as tmp:
        publish = Path(tmp) / 'result'
        publish.mkdir()
        (publish / 'synthesis.md').write_bytes(output)
        (publish / 'synthesis.html').write_bytes(page)
        write_json(publish / 'synthesis.json', sealed(result))
        require(not final.exists(), 'output already exists')
        publish.rename(final)
    # Keep non-final working records only on failure. Never delete arbitrary user files.
    cleanup_errors = []
    for name in ('request.json','candidate.json','candidate.md'):
        try:
            (work / name).unlink()
        except OSError as exc:
            cleanup_errors.append(str(exc))
    try:
        work.rmdir()
    except OSError as exc:
        cleanup_errors.append(str(exc))
    return {'status': status, 'output': str(final), **result['audit'], 'cleanup_warnings': cleanup_errors}


def reuse(project, retrieve_run, run, task):
    """Check one existing publication against the requested snapshot; never write or relabel it."""
    return _reuse(project, retrieve_run, run, task)


def _reuse(project, retrieve_run, run, task, *, verified=None, historical=False):
    folder, _ = run_paths(project, run, 'synthesize')
    result = unseal(decode(read_bytes(folder / 'synthesis.json')))
    require(result.get('schema_version') == SCHEMA and result.get('skill_version') == VERSION and result.get('run') == run, 'unsupported/mismatched published run')
    require({p.name for p in folder.iterdir()}=={'synthesis.json','synthesis.md','synthesis.html'}, 'unexpected/missing publication files')
    for entry in folder.iterdir(): require(safe_path(entry).is_file(), 'invalid publication file')
    original = result['input']['retrieve_run']
    origin_snapshot,evidence = verified if verified is not None and original == retrieve_run else upstream(project,original)
    require(origin_snapshot==result['input'], 'original upstream changed')
    fields(result, ('schema_version','skill_version','run','input','task','abstract','units','dispositions','paragraphs','review','limitations','publication','audit'), ('verification','increments'), label='publication')
    information.validate_context(result.get('verification', {}), evidence)
    if result.get('increments') and result['increments'] != increments.context(project, original, evidence):
        raise ValueError('frozen increment context changed')
    require(isinstance(result['dispositions'],dict) and set(result['dispositions'])==set(evidence), 'published disposition coverage mismatch')
    audit = result['audit']
    validate_review(result['review'])
    review = result['review']['method']
    stage = 'passed' if review == 'independent_context' else 'provisional'
    status = min((origin_snapshot['retrieval_status'], stage), key=('blocked','provisional','passed').index)
    require(audit.get('status') == status and audit.get('synthesis_status') == stage and audit.get('structural_status') == 'passed' and audit.get('source_truth') == 'unverified', 'invalid published audit')
    for name, field in (('synthesis.md','markdown_hash'), ('synthesis.html','html_hash')):
        require(digest(read_bytes(folder / name)) == audit[field], 'published output hash mismatch: ' + name)
    task=task_config(task)
    snapshot=origin_snapshot if original==retrieve_run else (verified[0] if verified is not None else upstream(project,retrieve_run)[0])
    if task != result['task']: return {'status':'not_applicable','reason':'task_changed','run':run}
    if snapshot['input_identity']!=result['input']['input_identity']: return {'status':'not_applicable','reason':'input_changed','run':run}
    if not historical and information.verification_context(project, evidence, run=retrieve_run) != result.get('verification', {}):
        return {'status':'not_applicable','reason':'verification_changed','run':run}
    if not historical and increments.context(project, retrieve_run, evidence) != result.get('increments', {}):
        return {'status':'not_applicable','reason':'increments_changed','run':run}
    return {'status': status, 'run': run, 'retrieve_run': original, 'requested_retrieve_run':retrieve_run,'requested_web_captures':snapshot['web_captures'],'output': str(folder)}


def compile_file(project, run, path):
    """Compile a reviewed standalone host draft against the frozen upstream."""
    final, work = run_paths(project, run, 'synthesize')
    require(work.is_dir() and not final.exists(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(request['input'] == snapshot, 'upstream changed since prepare')
    obj = decode(read_bytes(Path(path)))
    fields(obj, ('draft','review','references'), label='reviewed draft')
    candidate, markdown = compile_draft(obj['draft'], evidence, request['task'], obj['review'])
    candidate['references'] = obj['references']
    validate_candidate(candidate, parse_document(markdown, zh=request['task']['language'].lower().startswith('zh')),
                       evidence, request['task'])
    write_json(work / 'candidate.json', candidate, overwrite=True)
    atomic(work / 'candidate.md', markdown.encode('utf-8'))
    return {'status':'prepared','work':str(work)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('prepare','compile','finish','reuse'):
        p = sub.add_parser(name)
        p.add_argument('--project', required=True)
        p.add_argument('--run', required=True)
        if name == 'compile':
            p.add_argument('--draft', required=True)
        elif name != 'finish':
            p.add_argument('--retrieve-run', required=True)
            p.add_argument('--task', required=True)
    args = parser.parse_args()
    def operation():
        if args.command == 'finish':
            return finish(args.project,args.run)
        if args.command == 'compile':
            return compile_file(args.project,args.run,args.draft)
        operation = prepare if args.command == 'prepare' else reuse
        return operation(args.project,args.retrieve_run,args.run,decode(read_bytes(Path(args.task))))
    return cli_result(operation)


if __name__ == '__main__':
    sys.exit(main())
