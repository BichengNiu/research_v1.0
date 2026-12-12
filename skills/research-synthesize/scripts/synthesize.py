#!/usr/bin/env python3
"""Deterministic handoff and publication gate for research-synthesize (stdlib only)."""
import argparse
import html
from datetime import date
from decimal import Decimal
from urllib.parse import urlsplit
import re
import sys
import unicodedata
from difflib import SequenceMatcher
import tempfile
from pathlib import Path

# The installed toolkit is one versioned distribution; Retrieve owns the shared contract.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'research-retrieve/scripts'))
from common import (VERSION as RETRIEVE_SKILL_VERSION, canonical, digest, decode, nonempty, atomic,
                    fields, sequence, safe_path, read_bytes, read_json, write_json, load_record, save_record,
                    seal as sealed, unseal, run_paths, ensure_available, distinct_contexts, cli_result,
                    reader_location)
import information
import increments
from retrieve import read_publication

VERSION = '0.5.2'
SCHEMA = 'synthesis-10'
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


def prepare_snapshot(project, run, task, snapshot, *, verification=None, increment_context=None, source_context=None):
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
    if source_context:
        request['source_context'] = source_context
    with tempfile.TemporaryDirectory(prefix='.prepare-', dir=work.parent) as tmp:
        prepared = Path(tmp) / 'request'
        prepared.mkdir()
        save_record(prepared / 'request.json', request)
        require(not work.exists() and not final.exists(), 'run already exists')
        prepared.rename(work)
    return {'status': 'prepared', 'work': str(work), 'input': snapshot, 'task': task}


def validate_source_context(context, evidence):
    require(isinstance(context, dict) and set(context) <= {row['source'] for row in evidence.values()},
            'invalid source context')
    for source, metadata in context.items():
        require(isinstance(metadata, dict) and metadata
                and set(metadata) <= {'title', 'author', 'publisher', 'date'}, 'invalid source metadata: ' + source)
        for record in metadata.values():
            fields(record, ('value', 'quote'), label='source context')
            require(nonempty(record['value']) and nonempty(record['quote']), 'empty source context')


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
TABLE_SEPARATOR = re.compile(r'(?<!\\)\|')


def check_inline_syntax(text, *, bold=False):
    plain=re.sub(r'\*\*([^*]+)\*\*',r'\1',text) if bold else text
    plain=NOTE.sub('',CITE.sub('',plain))
    require(not re.search(r'[`*]|!\[|~~|(?<!\w)_+[^_\n]+_+(?!\w)|\]\s*\[|\\[!#*_[\]`]|^\s*\[[^\]]+\]:',plain), 'unsupported inline Markdown')


def parse_block(body, pid):
    """Limited candidate grammar; rejects unsupported block syntax."""
    lines = body.splitlines()
    # Whole-block notes are a separate marker after a table or list, not a row/item claim.
    note = lines.pop() if len(lines) > 1 and NOTE.fullmatch(lines[-1]) else None
    if any(TABLE_SEPARATOR.search(line) for line in lines):
        require(len(lines) >= 3 and all(line.startswith('|') and line.endswith('|') for line in lines),
                'invalid table structure: ' + pid)
        rows = [[cell.strip() for cell in TABLE_SEPARATOR.split(line[1:-1])] for line in lines]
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
        return {'kind': 'table', 'rows': rows, **({'note': note} if note else {})}
    matches = [LIST_ITEM.fullmatch(line) for line in lines]
    if any(re.match(r'^\s*(?:[-*+]|[0-9]+[.)])\s+', line) for line in lines):
        require(all(matches), 'invalid or nested list: ' + pid)
        items = [m.groups() for m in matches]
        ordered = items[0][0].endswith('.')
        require(all(mark.endswith('.') == ordered for mark, _ in items), 'mixed list types: ' + pid)
        if ordered:
            require([mark for mark, _ in items] == [str(i) + '.' for i in range(1, len(items)+1)], 'ordered list numbering: ' + pid)
        require(all(substantive(text) and CITE.search(text) for _, text in items), 'list item needs content and evidence citation: ' + pid)
        return {'kind': 'ol' if ordered else 'ul', 'items': items, **({'note': note} if note else {})}
    require(substantive(body), 'citation-only block: ' + pid)
    return {'kind': 'paragraph', 'lines': lines + ([note] if note else [])}


def block_lines(block):
    if block['kind'] == 'table':
        lines = ['| ' + ' | '.join(row) + ' |' for row in block['rows']]
    elif block['kind'] in {'ol', 'ul'}:
        lines = [mark + ' ' + text for mark, text in block['items']]
    else:
        return block['lines']
    return lines + ([block['note']] if block.get('note') else [])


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
            if not TABLE_SEPARATOR.search(line):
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
    """Read explicit citation clusters; punctuation inside a claim has no semantic meaning here."""
    groups=list(GROUP.finditer(text))
    previous=0
    claims=[]
    for group in groups:
        prefix=NOTE.sub('',text[previous:group.start()]).replace('**','').lstrip()
        if previous:
            separator=CLAIM_BREAK.match(prefix)
            require(separator, 'claims must be separated by sentence punctuation: '+label)
            prefix=prefix[separator.end():].lstrip()
        claim=CLAIM_EDGE.sub('',prefix)
        require(substantive(claim), 'citation cluster lacks a preceding claim: '+label)
        require(not re.search(EID,CITE.sub('',claim)), 'bare evidence ID: '+label)
        cited=CITE.findall(group.group())
        require(len(set(cited))==len(cited), 'duplicate evidence in citation cluster: '+label)
        claims.append((prefix.rstrip(),cited))
        previous=group.end()
    require(groups and not CLAIM_EDGE.sub('',NOTE.sub('',text[previous:]).replace('**','')), 'uncited trailing content: '+label)
    return claims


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
    paragraphs = text.split('\n\n')
    require(nonempty(text) and '\r' not in text and all(p and p == p.strip() and '\n' not in p for p in paragraphs),
            'abstract must be nonempty paragraphs separated by one blank line')
    require(not re.search(r'<!--|-->|<[^>]*>|\]\s*\(|\[\^|\[!N|^#', text),
            'abstract must be plain text with evidence citations only')
    refs = set(CITE.findall(text))
    plain = CITE.sub('', text)
    require(refs and refs <= included, 'abstract citations must refer to included body evidence')
    require(substantive(plain) and not re.search(r'\[E[^\]\n]*\]', plain), 'invalid abstract text/citation')
    reject_manual_citations(plain, 'abstract')
    check_inline_syntax(plain)
    for paragraph in paragraphs:
        for statement, cited in claim_groups(paragraph, 'abstract'):
            validate_claim_support(statement, cited, evidence, 'abstract')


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
    # Portable plain outline in Markdown; same labels and order as HTML.
    md = ['## '+name,'',label,'']
    md.extend('  '*(n['level']-1)+'- '+n['title'] for n in nodes)
    return md, section


def validate_review(review):
    fields(review, ('method','origin','coverage_note','fidelity_note','unresolved'), ('first_context','second_context'), label='semantic review')
    if review['method']=='independent_context':
        require(distinct_contexts(review), 'independent review requires distinct context identifiers')
    require(review['method'] in {'same_context','independent_context'} and all(nonempty(review[k]) for k in ('origin','coverage_note','fidelity_note')), 'missing semantic review provenance/notes')
    strings(review['unresolved'], 'unresolved', allow_empty=True)


class InvalidAbstract(ValueError):
    """The candidate's abstract failed structural or citation validation."""


# The model supplies each substantive claim once; numbering and citations are derived.
def draft_fields(value, required, optional=(), label='draft'):
    """Project untrusted model output onto the semantic contract before compilation.

    Required fields are never inferred. Unknown fields cannot contribute content or
    evidence coverage. The canonical candidate/publication is still strictly checked.
    """
    if not isinstance(value, dict):
        fields(value, required, optional, label)
    allowed = set(required) | set(optional)
    projected = {key: item for key, item in value.items() if key in allowed}
    fields(projected, required, optional, label)
    value.clear()
    value.update(projected)


def draft_text(value, label):
    require(nonempty(value) and '\n' not in value and '\r' not in value and
            not re.search(r'<!--|-->|[\[\]<>]|^#', value), 'invalid plain text: ' + label)
    return value.strip()


def markdown_text(text):
    """Escape literal pipes before the program adds table delimiters."""
    return text.replace('|', r'\|')


MARKDOWN_LITERAL = re.compile(r'([\\`*_\[\]<>|])')


def md_literal(text):
    """External text (titles, authors, limitations, notes) as literal Markdown, safe inside table cells."""
    return MARKDOWN_LITERAL.sub(r'\\\1', str(text))


def quote_span(row):
    return row['source'], row['location'], row.get('quote_start'), row['quote']


def value_pattern(row):
    """The atom's complete value literal, not a substring of a longer number (5% inside 15%)."""
    return re.compile(r'(?<![\d.\-−])' + re.escape(row['value_literal']) + r'(?!\d|\.\d)')


def known(value):
    """A recorded field value, or None when missing or unknown."""
    return value.strip() if nonempty(value) and value.strip().casefold() != 'unknown' else None


def release_date(value, label='publication_date'):
    """ISO form of a recorded release date (2026年10月 → 2026-10); anything but a real calendar date is rejected."""
    text = known(value)
    if not text:
        return None
    if written := re.fullmatch(r'(\d{4})年(?:(\d{1,2})月(?:(\d{1,2})日)?)?', text):
        text = '-'.join([written[1], *(f'{int(part):02}' for part in written.groups()[1:] if part)])
    valid = re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', text)
    try:
        valid = valid and date.fromisoformat(text + {4: '-01-01', 7: '-01', 10: ''}[len(text)])
    except ValueError:
        valid = None
    require(valid, 'invalid cited publication date: ' + label)
    return text


CN_DIGITS = '一二三四五六七八九'
MONTH_NAMES = ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec')
# One grammar for claims and reference periods: a year (not 4730亿 or 2010%), a month (1月, 二月, 十二月,
# Feb or February, not 月度), a quarter (Q1, 1季度, 第一季度) and a half-year (上半年, H2, first half).
PERIOD = re.compile(
    r'(?P<year>(?<![\d.])(?:19|20)\d{2})(?![\d.]|\s*(?:亿|万|千|百|%|％))'
    r'|(?:(?<!\d)(?P<month>1[0-2]|0?[1-9])|(?<![一二三四五六七八九十])(?P<cn_month>十[一二]?|[一二三四五六七八九]))\s*月(?!度)'
    r'|\b(?P<en_month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may(?=\s+\d)|'
    r'jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b'
    r'|[Qq](?P<q>[1-4])\b|(?:第)?(?P<quarter>[1-4一二三四])\s*季度'
    r'|(?P<h1>上半年|\b[Hh]1\b|first half)|(?P<h2>下半年|\b[Hh]2\b|second half)', re.I)


def cn_value(digits):
    """Value of a Chinese numeral up to 十二 (一, 十, 十二)."""
    return sum((CN_DIGITS.index(d) + 1) if d in CN_DIGITS else 10 for d in digits)


def periods(text):
    """Every (kind, value) period the text names: ('year', 2026), ('month', 2), ('quarter', 1), ('half', 2)."""
    found = set()
    for match in PERIOD.finditer(text or ''):
        if match['year']:
            found.add(('year', int(match['year'])))
        elif match['month'] or match['cn_month']:
            found.add(('month', int(match['month']) if match['month'] else cn_value(match['cn_month'])))
        elif match['en_month']:
            found.add(('month', MONTH_NAMES.index(match['en_month'][:3].lower()) + 1))
        elif match['q'] or match['quarter']:
            digit = match['q'] or match['quarter']
            found.add(('quarter', int(digit) if digit.isdigit() else cn_value(digit)))
        else:
            found.add(('half', 1 if match['h1'] else 2))
    return found


def states_period(text, row):
    """The text names every year, quarter, month and half of the row's reference period."""
    return periods(row.get('reference_period')) <= periods(text)


def period_conflict(text, row):
    """The text names another period of a kind the row specifies (2026 for a 2027 row) but not the row's own."""
    named = periods(text)
    kinds = {kind for kind, _ in named}
    return any(mark not in named and mark[0] in kinds for mark in periods(row.get('reference_period')))


def stated_values(text, row):
    """Occurrences of the row's complete value whose following unit suffix fits the row's unit."""
    return [match for match in value_pattern(row).finditer(text)
            if unit_compatible(VALUE_UNIT.match(text, match.end()), row)]


def states_value(statement, row):
    """The statement names the atom's value with a compatible unit and its whole reference period."""
    return bool(stated_values(statement, row)) and states_period(statement, row)


def cite_quoted_values(claim, statement, evidence):
    """Cite the atoms of an already cited quote whose literal value the body claim states.

    Atoms split from one quoted sentence share its span; stating one of their values (with its
    period) for the same institution as a cited sibling is the same supported use, not an omission
    of that atom. A sibling of another indicator qualifies only when its value occurs once in the
    quote and no cited evidence already supplies that value, so the stated number cannot belong to
    a different measure (headline vs core 2.0%, or another year's 2.0% forecast).
    """
    sibling = lambda row: (quote_span(row), row.get('original_institution'))
    cited = {sibling(evidence[eid]) for eid in claim['evidence_ids']}
    measures = {(*sibling(evidence[eid]), evidence[eid].get('indicator')) for eid in claim['evidence_ids']}
    values = {evidence[eid].get('value_literal') for eid in claim['evidence_ids']}
    places = {known(evidence[eid].get('geography')) for eid in claim['evidence_ids']}
    for eid, row in evidence.items():
        if (eid in claim['evidence_ids'] or not nonempty(row.get('value_literal'))
                or sibling(row) not in cited or not states_value(statement, row)):
            continue
        # Another geography of the same quote (UAE vs Dubai) must be named, not inferred from a shared number.
        if (place := known(row.get('geography'))) and place not in places and place not in statement:
            continue
        if ((*sibling(row), row.get('indicator')) in measures
                or (row['value_literal'] not in values and len(value_pattern(row).findall(row['quote'])) == 1)):
            claim['evidence_ids'].append(eid)
            values.add(row['value_literal'])


def claim_citations(claim, evidence, statement=None):
    refs = ids(claim['evidence_ids'], EID, 'claim')
    require(refs <= evidence.keys(), 'unknown claim evidence')
    if statement is not None:
        cite_quoted_values(claim, statement, evidence)
    return ''.join('[' + eid + ']' for eid in claim['evidence_ids'])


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
               () if add_unit is None else ('note',), label='claim')
        statement = draft_text(claim['text'], 'claim')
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
        marker = add_unit(claim, statement, note) if add_unit is not None else ''
        parts.append(markdown_text(text) + citations + marker)
    if not parts:
        return ''
    # Each claim is its own sentence; a semicolon chain reads as one run-on sentence.
    end = '。' if zh else '. '
    return end.join(parts).rstrip() + end.rstrip()


def compile_block(block, evidence, zh, units, notes, *, unit_offset=0, note_offset=0):
    """Create a single mapped block; each claim is used exactly once."""
    kind = block.get('kind') if isinstance(block, dict) else None
    def add_note(owner, text=None):
        if owner.get('note') is None:
            owner.pop('note', None)
        text = owner.get('note') if text is None else text
        if text is None:
            return ''
        nid = f'N{note_offset + len(notes)+1:03}'
        notes.append(dict(id=nid, text=draft_text(text, 'note')))
        return '[!' + nid + ']'

    def add_unit(claim, text, note=None):
        uid = f'S{unit_offset + len(units)+1:03}'
        units.append(dict(id=uid, statement=text, evidence_ids=claim['evidence_ids']))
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
        draft_fields(block, ('kind','claims'), ('note',), label='paragraph')
        return render(block['claims']) + add_note(block)
    if kind in {'ul','ol'}:
        draft_fields(block, ('kind','items'), ('note',), label='list')
        return with_block_note('\n'.join(('- ' if kind == 'ul' else f'{i}. ') + render(item)
                         for i,item in enumerate(sequence(block['items'],'items'),1)))
    if kind == 'table':
        draft_fields(block, ('kind','headers','rows'), ('note',), label='table')
        headers = [markdown_text(draft_text(v,'table header')) for v in sequence(block['headers'],'headers')]
        require(bool(headers), 'table needs headers')
        rows = [headers, ['---']*len(headers)]
        data_rows = sequence(block['rows'],'rows')
        require(bool(data_rows), 'table needs data rows')
        for row in data_rows:
            draft_fields(row, ('cells','evidence_ids'), ('note',), label='table row')
            cells = [draft_text(cell,'table cell') for cell in sequence(row['cells'],'table cells')]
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
            marker = add_unit(row, statement)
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
    """Reflow long prose at sentence or clause breaks outside inline spans, without changing its citations."""
    metric = 'han_characters' if zh else 'words'
    limit = PARAGRAPH_LIMIT[metric]
    measure = length or (lambda part: count_length(part, metric))
    if measure(text) <= limit:
        return [text]
    boundary = re.compile(r'[。！？；，](?!\d)' if zh else r'[.!?;]\s+')
    cuts = outside_inline(text, [match.end() for match in boundary.finditer(text)])
    clauses = [text[start:end].strip() for start, end in zip([0, *cuts], [*cuts, len(text)]) if text[start:end].strip()]
    groups, group, size = [], [], 0
    joiner = '' if zh else ' '
    for part in clauses:
        part_length = measure(part)
        require(length is None or part_length <= limit, 'published paragraph exceeds length limit; shorten the cited clause')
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


# Retrieve taxonomy-1 primary type; a selected direct forecast answers the research question itself.
FORECAST_TYPE = '预测/估计数据'
OMISSION_PREFIX = {True: '未纳入重要证据：', False: 'Important evidence omitted: '}


def required_importance(row):
    """Program floor for importance, derived from the frozen selection and extraction classification."""
    return row.get('relevance') == 'direct' and row.get('information_type') == FORECAST_TYPE


def omission_notice(row, reason, zh):
    return OMISSION_PREFIX[zh] + row['summary'] + ('（' if zh else ' (') + reason + ('）' if zh else ')')


def fact_text(value):
    return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', known(value) or '').casefold())


def fact_key(row, statement=''):
    """Identify a quantitative fact while preserving geography, unit, direction and period qualifiers."""
    agency, indicator = (fact_text(row.get(key)) for key in ('original_institution', 'indicator'))
    literal = row.get('value_literal') or ''
    numbers = amount_tokens(literal)
    if not (agency and indicator and numbers):
        return None
    period = re.sub(r'(\d{4})年(?=年底|年初|$)', r'\1', known(row.get('reference_period')) or '')
    if annual := re.fullmatch(r'(\d{4})(?:年?全年|[eEfF])?', period):
        period = annual[1]
    if period == '全年' and statement:
        # A year's lead-in can govern several comma-separated indicators in the same sentence.
        matches = stated_values(statement, row)
        years = set()
        for match in matches:
            lead = re.split(r'[。！？；;]', statement[:match.start()])[-1]
            explicit = [value['year'] for value in PERIOD.finditer(lead) if value['year']]
            if explicit:
                years.add(explicit[-1])
        if len(years) == 1:
            period = years.pop()
    if not period:
        return None
    unit = unicodedata.normalize('NFKC', known(row.get('unit')) or
                                ('%' if '%' in literal or '%' in row.get('summary', '') else ''))
    # Retrieval records a verb-governed sign separately from the verbatim literal (e.g. 收缩3.9% → down).
    signed = tuple(-abs(n) if row.get('value_direction') == 'down' else n for n in numbers)
    # A recorded statistical basis (year over year vs quarter over quarter) or bound qualifier (超过3% vs 低于3%)
    # separates otherwise equal figures.
    return (agency, indicator, fact_text(period), fact_text(row.get('geography')), unit, signed,
            fact_text(row.get('basis')), fact_text(row.get('qualifier')))


def covered_evidence(units, evidence):
    """Resolve equivalent cited facts without changing which source positions were actually cited."""
    used = {eid for unit in units for eid in unit['evidence_ids']}
    keys = set()
    contexts = {}
    for unit in units:
        statement = unit['statement']
        institutions = {name for eid in unit['evidence_ids']
                        if (name := known(evidence[eid].get('original_institution')))}
        for eid in unit['evidence_ids']:
            row = evidence[eid]
            if key := fact_key(row, statement):
                keys.add(key)
        for name in institutions:
            passages = re.split(r'[。！？；;]', statement) if len(institutions) > 1 else [statement]
            contexts.setdefault(fact_text(name), []).extend(
                fact_text(passage) for passage in passages
                if len(institutions) == 1 or names_institution(passage, name))
    for eid, row in evidence.items():
        if eid in used:
            continue
        if (key := fact_key(row)) and (key in keys or (
                not key[3] and any(k[:3] == key[:3] and k[4:] == key[4:] for k in keys))):
            used.add(eid)
        elif not row.get('value_literal'):
            agency = fact_text(row.get('original_institution'))
            terms = [fact_text(term) for term in row.get('subjects', []) if len(fact_text(term)) >= 4]
            summary = fact_text(row.get('summary'))
            if agency and any(
                (summary and summary in passage) or
                (len(terms) >= 3 and len(summary) >= 12 and summary[-4:] in passage
                 and sum(term in passage for term in terms) >= len(terms) - 1)
                for passage in contexts.get(agency, ())
            ):
                used.add(eid)
    return used


def disclosed_limitations(limitations, dispositions, evidence, zh, covered):
    """Replace every program omission notice with the notices of the important facts the body does not cover."""
    kept = [text for text in limitations if not text.startswith(OMISSION_PREFIX[zh])]
    notices = [omission_notice(evidence[eid], d['reason'], zh) for eid, d in dispositions.items()
               if d['status'] == 'omitted' and d['important'] and eid not in covered]
    return list(dict.fromkeys([*kept, *notices]))


def current_disclosures(limitations, candidate, evidence, zh):
    """(limitations, review) of a candidate measured against its own body units, as validation computes them."""
    covered = covered_evidence(candidate['units'], evidence)
    limitations, review = reconcile_review(limitations, candidate['review'], covered, evidence)
    return disclosed_limitations(limitations, candidate['dispositions'], evidence, zh, covered), review


def complete_draft(draft, evidence, task, review, body, markdown, used):
    fields(draft, ('title','blocks','abstract','important_evidence','omissions','limitations'), label='draft')
    important = set(strings(draft['important_evidence'],'important evidence',allow_empty=True))
    require(important <= evidence.keys(), 'unknown important evidence')
    important |= {eid for eid, row in evidence.items() if required_importance(row)}
    omissions = draft['omissions']
    require(isinstance(omissions,dict) and omissions.keys() <= evidence.keys(),
            'invalid or unknown omission evidence ID')
    missing = sorted(set(evidence)-set(used)-{eid for eid, reason in omissions.items() if nonempty(reason)})
    require(not missing, 'omissions must explain every unused evidence ID: ' + ', '.join(missing))
    dispositions = {eid: dict(status='included',important=eid in important)
                    if eid in used else dict(status='omitted',important=eid in important,reason=omissions[eid])
                    for eid in evidence}
    zh = task['language'].lower().startswith('zh')
    abstract = render_abstract(draft['abstract'], evidence, zh, body['units'], body['paragraphs'], markdown)
    covered = covered_evidence(body['units'], evidence)
    # The review page reads findings from limitations; a finding missing there would vanish silently.
    recorded = {text.removeprefix(REVIEW_PREFIX) for text in strings(draft['limitations'], 'limitations', allow_empty=True)
                if text.startswith(REVIEW_PREFIX)}
    undisclosed = [text for text in strings(review['unresolved'], 'unresolved', allow_empty=True) if text not in recorded]
    require(not undisclosed, 'unresolved semantic review must be disclosed in limitations: ' + '; '.join(undisclosed))
    limitations, review = reconcile_review(draft['limitations'], review, covered, evidence)
    candidate = dict(abstract=abstract, **body, dispositions=dispositions,
                     limitations=disclosed_limitations(limitations, dispositions, evidence, zh, covered),
                     review=review, references=[])
    return candidate, markdown


def compile_draft(draft, evidence, task, review, *, max_heading_level=4):
    return complete_draft(draft, evidence, task, review,
                          *compile_body(draft, evidence, task, max_heading_level=max_heading_level))


REPORTING = re.compile(r'(?:预计|预测|预期|认为|指出|表示|估计|强调|警告|提示|判断|测算|称)')
# A hyphen after a number or percent sign joins a range (3%-4%, 2026-2027); it is not a minus sign.
AMOUNT = re.compile(r'(?<![A-Za-z\d.])(?:(?<![\d.%％])[-+−])?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?')
CITED_MATERIAL = re.compile(r'[（(](?:所引资料[：:]|cited material:)\s*([^）)]+)[）)]', re.I)
INTERNAL_PROSE = re.compile(r'短证据\s*ID|\bevidence_ids\b|(?:原句|原文)未明示(?:地域|范围)|按正文归属为'
                            r'|@E\d+\b|\bE[0-9a-f]{6,23}\b', re.I)


def amount_tokens(text):
    normalized = unicodedata.normalize('NFKC', text)
    return [Decimal(match[0].replace(',', '').replace('−', '-')) for match in AMOUNT.finditer(normalized)]


def valid_source_name(text):
    return (text.casefold().strip(' ：:') not in {'报告', '该报告', '未知', 'report', 'unknown'}
            and not text.rstrip().endswith(('：', ':'))
            # A reporting verb left on the name (Emirates NBD认为) is quoted wording, not an institution.
            and not REPORTING.search(text.rstrip()[-2:]))


def validate_claim_support(text, refs, evidence, label):
    require(not INTERNAL_PROSE.search(text) and not ID_RUN.search(text), label + ': internal wording in claim')
    rows = [evidence[eid] for eid in refs]
    names = credit_labels(rows)
    for match in CITED_MATERIAL.finditer(text):
        claimed = {fact_text(name) for name in re.split(r'[、;；]', match[1])}
        require(claimed <= names, label + ': cited material institution does not match cited evidence')
    # Verbatim context counts: table-row years live in the header anchor, a report's month in its release date.
    supported = {number for row in rows
                 for source in (row.get('quote'), row.get('value_literal'), row.get('reference_period'),
                                row.get('report_title'), *(a['quote'] for a in row.get('relation_anchors', ())))
                 for number in amount_tokens(source or '')}
    supported |= {Decimal(part) for row in rows for part in re.findall(r'\d+', known(row.get('publication_date')) or '')}
    # A recorded downward value (收缩3.9% → 3.9, down) may be written with its sign.
    supported |= {-abs(number) for row in rows if row.get('value_direction') == 'down'
                  for number in amount_tokens(row.get('value_literal') or '')}
    decline = DECLINE.search(text)
    unsupported = [number for number in amount_tokens(text)
                   if number not in supported and not (decline and number >= 0 and -number in supported)]
    require(not unsupported, label + ': unsupported numbers in cited sentence: ' + ', '.join(map(str, unsupported)))
    flipped = direction_conflicts(text, rows)
    require(not flipped, label + ': value direction contradicts cited evidence: ' + ', '.join(flipped))


RISE = re.compile(r'增长|上升|上涨|回升|提高|扩大|增加|反弹|\b(?:grow(?:s|n|ing|th)?|grew|ris(?:e|es|en|ing)|rose|'
                  r'increas(?:e|es|ed|ing)|expand(?:s|ed|ing)?|expansion|rebound(?:s|ed|ing)?)\b', re.I)
DECLINE = re.compile(r'收缩|下降|下滑|下跌|减少|萎缩|负增长|\b(?:declin(?:e|es|ed|ing)|contract(?:s|ed|ing|ion)?|fell|'
                     r'fall(?:s|en|ing)?|shr(?:ink|inks|inking|ank|unk)|drop(?:s|ped|ping)?)\b', re.I)


def direction_conflicts(text, rows):
    """Stated values whose sign or governing verb reverses the recorded value_direction (收缩3.9% as 增长3.9%).

    Only magnitudes on which every cited row with that magnitude records the same direction are checked.
    """
    directions = {}
    for row in rows:
        for number in amount_tokens(row.get('value_literal') or ''):
            directions.setdefault(abs(number), set()).add(row.get('value_direction'))
    normalized = unicodedata.normalize('NFKC', text)
    flipped = []
    for match in AMOUNT.finditer(normalized):
        number = Decimal(match[0].replace(',', '').replace('−', '-'))
        recorded = directions.get(abs(number), set())
        if len(recorded) != 1 or (direction := next(iter(recorded))) not in ('up', 'down'):
            continue
        governing = governing_direction(normalized, match.start(), match.end())
        if direction == 'down':
            wrong = number > 0 and governing == 'up'
        else:
            wrong = number < 0 or governing == 'down'
        if wrong:
            flipped.append(match[0])
    return flipped


def governing_direction(text, start, end):
    """'up' or 'down' from a direction word grammatically attached to the amount, else None.

    Attached means directly before it (增长3.9%, 收缩了3.9%, 下降至3.9%) or directly after its unit
    (3.9%的增长, 3.9%的负增长). A transition such as 由收缩转为3.9%的增长 is governed by the attached word;
    wording that attaches no direction leaves the amount to semantic review.
    """
    link = r'(?:了|为|至|到|达|\s+by)?\s*$'
    lead = re.search(r'(?:' + DECLINE.pattern + '|' + RISE.pattern + ')' + link, text[max(0, start - 16):start], re.I)
    if lead:
        return 'down' if DECLINE.fullmatch(re.sub(link, '', lead[0])) else 'up'
    trail = re.match(r'\s*(?:[%％‰]|个百分点|percent|per\s+cent|percentage\s+points?)?\s*(?:的)?\s*(?:正)?',
                     text[end:end + 24], re.I)
    position = end + trail.end()
    if DECLINE.match(text, position):
        return 'down'
    if RISE.match(text, position):
        return 'up'
    return None


def validate_sections(document, paragraphs, units, evidence, *, body_only=False):
    """Check headings everywhere; cross-section repeated facts only on the merged document.

    A section body has no host-supplied top-level boundary, so two of its subheadings are not
    two sections; the merged document is the only place cross-section facts can be judged.
    """
    titles, repeated = [], []
    by_paragraph = {p['id']: p['unit_ids'] for p in paragraphs}
    section = None
    first_section = {}
    for kind, node in document['order']:
        if kind == 'heading':
            require(not INTERNAL_PROSE.search(node['title']) and not ID_RUN.search(node['title']),
                    'internal wording in heading: ' + node['title'])
            if node['level'] == 1:
                continue
            title = re.sub(r'^(?:[一二三四五六七八九十百]+、|（[^）]+）|\d+\.\s*)', '', node['title'])
            normalized = fact_text(title).removesuffix('并存')
            prefix = fact_text(re.split(r'[，,：:]', title, maxsplit=1)[0])
            for old, old_prefix, old_title in titles:
                same_period = periods(title) == periods(old_title)
                near = min(len(old), len(normalized)) >= 8 and (
                    SequenceMatcher(None, old, normalized).ratio() >= .86
                    or (normalized[:5] == old[:5] and SequenceMatcher(None, old, normalized).ratio() >= .78))
                require(not (normalized == old or (same_period and (near or (len(prefix) >= 7 and prefix == old_prefix)))),
                        f'duplicate section headings: {old_title} / {title}')
            titles.append((normalized, prefix, title))
            if node['level'] == 2:
                section = title
        elif section and not body_only:
            for uid in by_paragraph[node]:
                statement, refs = units[uid]
                for eid in refs:
                    row = evidence[eid]
                    key = fact_key(row, statement)
                    if key and set(amount_tokens(row['value_literal'])) & set(amount_tokens(statement)):
                        prior = first_section.setdefault(key, section)
                        if prior != section:
                            repeated.append(f'repeated quantitative fact across sections: {prior} / {section} ({uid}, {eid})')
    # Every repeat is reported together so one bounded repair round can address them all.
    require(not repeated, '; '.join(dict.fromkeys(repeated)))


def name_text(value):
    return re.sub(r'\s+', '', value).casefold()


def institution_names(part, quote):
    """Recorded name, bracketed alias, base name and a reporting short form anchored in the quote."""
    names = {name_text(name) for name in (part, re.sub(r'[（(][^）)]*[）)]', '', part),
                                         *re.findall(r'[（(]([^）)]+)[）)]', part))}
    names = {name for name in names if len(name) >= 2}
    source = name_text(quote)
    for name in tuple(names):
        if name not in source:
            lead = re.match(r'[\u4e00-\u9fff]*', name).group()
            for size in range(min(len(lead), len(name) - 1), 1, -1):
                if re.search(re.escape(lead[:size]) + REPORTING.pattern, source):
                    names.add(lead[:size])
                    break
    return names


def names_institution(statement, institution, quote=''):
    """Each 、-joined institution must be named by one of its source-backed designations."""
    text = name_text(statement)
    return all(any(name in text for name in institution_names(part, quote))
               for part in institution.split('、') if part.strip())


def relay(row):
    """The citing report's institution of a relayed record (ISPI citing 摩根大通), else None."""
    citing = known(row.get('attribution'))
    return citing if citing and citing != known(row.get('original_institution')) else None


def relay_label(citing, original, zh):
    """Reader label of a citation chain; without an original it credits only the citing report."""
    if zh:
        return citing + '转引' + original
    return f'{original}, cited by {citing}' if original else 'cited by ' + citing


def credit_labels(rows):
    """Normalized source labels a claim may give its cited rows: original institutions and their citation chains."""
    labels = set()
    for row in rows:
        citing = relay(row)
        for part in (known(row.get('original_institution')) or '').split('、'):
            if part.strip():
                labels.add(fact_text(part))
                if citing:
                    labels.update(fact_text(relay_label(citing, part.strip(), zh)) for zh in (True, False))
        if citing:
            labels.update(fact_text(relay_label(citing, '', zh)) for zh in (True, False))
    return labels


def attribution_targets(statement, refs, evidence, zh):
    """Each unnamed source label with the cited evidence rows it is recorded for.

    A relayed figure keeps its chain: an unnamed original is credited as 「ISPI转引摩根大通」, and a named
    original whose citing report is unnamed gets 「ISPI转引」, so the figure is never left to the citing report.
    """
    targets = {}
    for eid in refs:
        row = evidence[eid]
        institution = row.get('original_institution')
        if nonempty(institution):
            citing = relay(row)
            relayed = citing and names_institution(statement, citing, row['quote'])
            for part in institution.split('、'):
                part = part.strip()
                if not part:
                    continue
                if not names_institution(statement, part, row['quote']):
                    targets.setdefault(relay_label(citing, part, zh) if citing else part, []).append(row)
                elif citing and not relayed:
                    targets.setdefault(relay_label(citing, '', zh), []).append(row)
    return targets


CLAUSE = re.compile(r'[，,；;：:。]')
ATTRIBUTION_MATCH = 8  # shortest verbatim quote fragment that identifies the clause restating it
VALUE_UNIT = re.compile(r'[%％‰]|/[^\s，,；;：:。（()）、]{1,4}')
ATTRIBUTED_CLAUSE_BREAK = re.compile(r'([，；;：:。！？!?]|(?<!\d),|,(?!\d)|\.(?=\s|$))')
SOURCE_VERB = re.compile(REPORTING.pattern + r'|数据显示|报告显示|统计显示|公布|'
                         r'\b(?:expects?|projects?|forecasts?|estimates?|reports?|said|says)\b', re.I)
SOURCE_INTRO = re.compile(r'^\s*(?:而|相比之下)?\s*(?:根据|据|according to\b)\s*', re.I)
SOURCE_PREDICATE = re.compile(r'^\s*(?:则|均|分别)?\s*(?:为|将|给出|is\b|put\b)', re.I)


def institution_index(evidence):
    """Resolve wording against the full frozen evidence, including institutions omitted from a cluster."""
    aliases = {}
    for row in evidence.values():
        for institution in (known(row.get('original_institution')) or '').split('、'):
            for name in institution_names(institution, row['quote']):
                aliases.setdefault(name, set()).add(institution.strip())
    patterns = []
    for alias in sorted(aliases, key=lambda name: (-len(name), name)):
        # Whitespace within English names is optional, but a short alias cannot match inside a word.
        pattern = r'\s*'.join(map(re.escape, alias))
        patterns.append(r'(?<![a-z])' + pattern + r'(?![a-z])')
    return aliases, re.compile('|'.join(patterns), re.I) if patterns else None


def clause_institutions(clause, index):
    """Find reporting subjects or a source introduction, in textual order."""
    aliases, pattern = index
    if verb := SOURCE_VERB.search(clause):
        lead = clause[:verb.start()].split('转引')[-1]
    elif intro := SOURCE_INTRO.match(clause):
        lead = clause[intro.end():]
    elif (first := pattern.search(clause)) and re.fullmatch(r'\s*(?:而|相比之下)?\s*', clause[:first.start()]):
        # Elliptical comparisons also use “甲为…，乙则为…”.
        lead = first[0] if SOURCE_PREDICATE.match(clause[first.end():]) else ''
    else:
        lead = ''
    groups = []
    for match in pattern.finditer(lead):
        names = aliases[name_text(match[0])]
        # A full name may be followed by that same institution's parenthesized alias.
        if not any(names & group for group in groups):
            groups.append(names)
    return groups


def attributed_amounts(text, index, indicators):
    """Find each stated amount and its governing source, period and explicitly named indicator."""
    institutions, marks, year_context = [], set(), set()
    parts = ATTRIBUTED_CLAUSE_BREAK.split(CITED_MATERIAL.sub('', text))
    for clause, separator in zip(parts[::2], ['', *parts[1::2]]):
        if separator and separator in '；;。！？!?.':
            institutions, marks = [], set()
        if named := clause_institutions(clause, index):
            institutions, marks = named, set()
        dates = list(PERIOD.finditer(clause))
        amounts = [match for match in AMOUNT.finditer(clause)
                   if not any(date.start() <= match.start() < date.end() for date in dates)]
        respective = re.search(r'分别|\brespectively\b', clause, re.I)
        paired = respective and len(institutions) == len(amounts)
        start, shared_indicator = 0, None
        for position, amount in enumerate(amounts):
            prefix = clause[start:amount.start()]
            if current := periods(prefix):
                kinds = {kind for kind, _ in current}
                marks = {mark for mark in marks if mark[0] not in kinds} | current
                if 'year' in kinds:
                    year_context = {mark for mark in current if mark[0] == 'year'}
            elif not marks and re.search(r'届时|同年|that year', prefix, re.I):
                marks = year_context
            lead = fact_text(prefix)
            nearest = max(((offset + len(metric), len(metric), metric) for metric in indicators
                           if (offset := lead.rfind(metric)) >= 0), default=None)
            indicator = nearest[2] if nearest else shared_indicator
            if paired:
                shared_indicator = indicator
            groups = [institutions[position]] if paired else institutions
            for names in groups:
                yield clause, amount, names, marks, indicator
            start = amount.end()
        if not amounts and (current := periods(clause)):
            marks = current
            if years := {mark for mark in current if mark[0] == 'year'}:
                year_context = years


def supports_attributed_amount(row, clause, amount, names, marks, indicator):
    issuers = (known(row.get('original_institution')) or '').split('、')
    if not names.intersection(issuers) or not nonempty(row.get('value_literal')):
        return False
    kinds = {kind for kind, _ in marks}
    if any(kind in kinds and (kind, value) not in marks for kind, value in periods(row.get('reference_period'))):
        return False
    if indicator and not any(indicator in fact_text(row.get(field)) for field in ('indicator', 'summary')):
        return False
    # A range or a qualified literal can contain more than one token; require the entire literal to match.
    return any(match.start() <= amount.start() < match.end() for match in stated_values(clause, row))


def validate_attributed_clauses(text, rows, index, indicators, label):
    """Check multiple named reporting sources against their own cited rows, clause by clause."""
    if index[1] is None:
        return
    amounts = list(attributed_amounts(text, index, indicators))
    if len({frozenset(names) for _, _, names, _, _ in amounts}) < 2:
        return
    issues = [f'{"/".join(sorted(names))} [{clause.strip()}] value {amount[0]}'
              for clause, amount, names, marks, indicator in amounts
              if not any(supports_attributed_amount(row, clause, amount, names, marks, indicator) for row in rows)]
    require(not issues, label + ': unsupported institution claim: ' + '; '.join(dict.fromkeys(issues)))


def clause_around(segment, start, end):
    """The clause of a segment containing the span start..end."""
    left = max((m.end() for m in CLAUSE.finditer(segment, 0, start)), default=0)
    right = next((m.start() for m in CLAUSE.finditer(segment, end)), len(segment))
    return segment[left:right]


def unit_compatible(suffix, row):
    """A unit suffix after a stated number can belong to the row only if the row's unit allows it (5% is not 5 家)."""
    measure = row.get('unit')
    if not suffix or not nonempty(measure) or measure.strip().casefold() == 'unknown':
        return True
    text = suffix.group()
    if text in '%％':
        return any(mark in measure for mark in ('%', '％', '百分'))
    if text == '‰':
        return '‰' in measure or '千分' in measure
    return text in measure


def value_position(segments, row):
    """Offset after the one occurrence of the row's value, narrowed by its reference years when repeated.

    Returns None when the value is not stated and False when its occurrence remains ambiguous.
    """
    text = ''.join(segments)
    def fits(index, match):
        # Even a single occurrence is the row's only if its clause, or else the claim, does not name another
        # period instead: a 2027 forecast is not credited beside the only 3% of a claim about 2026.
        clause = clause_around(segments[index], match.start(), match.end())
        return states_period(clause, row) or not (period_conflict(clause, row) or period_conflict(text, row))
    spots = [(index, match) for index, segment in enumerate(segments) for match in stated_values(segment, row)
             if fits(index, match)]
    if not spots:
        return None
    if len(spots) > 1:
        spots = [(index, match) for index, match in spots
                 if states_period(clause_around(segments[index], match.start(), match.end()), row)]
    if len(spots) != 1:
        return False
    index, match = spots[0]
    unit = VALUE_UNIT.match(segments[index], match.end())
    return index, unit.end() if unit else match.end()


def attribution_position(segments, rows):
    """(segment, offset) just after the stated value, else at the end of the clause restating the quote.

    A value stated more than once that its reference years cannot pin to one clause is not placed.
    """
    ambiguous = False
    for row in rows:
        if nonempty(row.get('value_literal')):
            position = value_position(segments, row)
            if position:
                return position
            ambiguous = ambiguous or position is False
    if ambiguous:
        return None
    # A shared fragment can name the period or geography without restating a forecast.
    qualitative = [row for row in rows if not nonempty(row.get('value_literal'))]
    if not qualitative:
        return None
    plain = lambda value: re.sub(r'[\s\W_]+', '', value)
    best, position = ATTRIBUTION_MATCH - 1, None
    for index, segment in enumerate(segments):
        start = 0
        for end in [m.start() for m in CLAUSE.finditer(segment)] + [len(segment)]:
            clause = plain(segment[start:end])
            for row in qualitative:
                quote = plain(row['quote'])
                size = SequenceMatcher(None, clause, quote, autojunk=False).find_longest_match(
                    0, len(clause), 0, len(quote)).size
                if size > best:
                    best, position = size, (index, len(segment[:end].rstrip()))
            start = end + 1
    return position


def attributed(segments, targets, zh):
    """Name each unnamed institution beside the value or clause it supports.

    Text that never restates the institution's evidence gets an explicit note on the citation,
    so the institution is not read as the author of a neighbouring clause.
    """
    single = isinstance(segments, str)
    segments = [segments] if single else list(segments)
    if not targets:
        return segments[0] if single else segments
    placed, unplaced = {}, []
    for name, rows in targets.items():
        position = attribution_position(segments, rows)
        if position is None:
            unplaced.append(name)
        else:
            placed.setdefault(position, []).append(name)
    opening, closing, join = ('（', '）', '、') if zh else (' (', ')', '; ')
    for (index, offset), names in sorted(placed.items(), reverse=True):
        segment = segments[index]
        segments[index] = segment[:offset] + opening + join.join(names) + closing + segment[offset:]
    if unplaced:
        label = '所引资料：' if zh else 'cited material: '
        segments[-1] = segments[-1].rstrip('。！？；;!?.，,：:').rstrip() + opening + label + join.join(unplaced) + closing
    return segments[0] if single else segments


def validate_candidate(candidate, document, evidence, task, *, body_only=False, finalizing=False):
    fields(candidate, ('units','dispositions','paragraphs','review','limitations','references','notes','abstract'), label='candidate')
    units = {}
    statements = {}
    reverse = {eid: set() for eid in evidence}
    for u in sequence(candidate['units'], 'units'):
        fields(u, ('id','statement','evidence_ids'), label='unit')
        uid = u['id']
        require(isinstance(uid, str) and re.fullmatch(r'S[0-9]{3,}', uid) and uid not in units, 'invalid/duplicate unit ID')
        require(nonempty(u['statement']), 'missing unit statement')
        refs = ids(u['evidence_ids'], EID, uid)
        require(refs <= evidence.keys(), 'unknown evidence in ' + uid)
        units[uid] = refs
        statements[uid] = markdown_text(u['statement'].strip().rstrip('。！？；;!?.，,：:').rstrip()).replace('**','')
        for eid in refs:
            reverse[eid].add(uid)
    dispositions = candidate['dispositions']
    require(isinstance(dispositions, dict) and dispositions.keys() == evidence.keys(), 'dispositions must cover exactly all input evidence')
    for eid, d in dispositions.items():
        fields(d, ('status','important'), ('reason',), 'disposition ' + eid)
        require(type(d['important']) is bool, 'importance must be boolean: ' + eid)
        require(d['important'] or not required_importance(evidence[eid]),
                'selected direct forecast must be important: ' + eid)
        refs = reverse[eid]
        if d['status'] == 'omitted':
            require(not refs and nonempty(d.get('reason')), 'omitted evidence needs reason and no unit: ' + eid)
        else:
            require(d['status'] == 'included' and refs and 'reason' not in d, 'invalid inclusion disposition: ' + eid)
    blocks = document['blocks']
    used_units = set()
    seen = set()
    for p in sequence(candidate['paragraphs'], 'paragraphs'):
        fields(p, ('id','unit_ids'), label='paragraph')
        pid = p['id']
        require(isinstance(pid, str) and pid in blocks and pid not in seen, 'unknown/duplicate paragraph')
        refs = ids(p['unit_ids'], r'S[0-9]{3,}', pid)
        require(refs <= units.keys(), 'unknown unit in ' + pid)
        require(not refs & used_units, 'duplicate unit mapping: '+pid)
        text = '\n'.join(block_lines(blocks[pid]))
        reject_manual_citations(CITE.sub('', text), pid)
        groups=block_claim_groups(blocks[pid],pid)
        require(len(groups)==len(p['unit_ids']), 'one citation cluster required per claim unit: '+pid
                + f" ({len(groups)} clusters, {len(p['unit_ids'])} units)")
        for uid,(statement,cited) in zip(p['unit_ids'],groups):
            require(set(cited)==units[uid], 'citation cluster/claim mismatch: '+pid)
            require(statement==statements[uid], 'claim text mismatch: '+pid+' '+uid)
        # Catch malformed bracket-style references as well as valid-looking unknown IDs.
        require(not re.search(r'\[\^?E[0-9A-Fa-f][^\]\n]*\]', CITE.sub('', text)), 'malformed evidence citation: ' + pid)
        seen.add(pid)
        used_units.update(refs)
    require(seen == blocks.keys() and used_units == units.keys(), 'unmapped paragraph or unused unit')
    require(list(blocks) == [p['id'] for p in candidate['paragraphs']], 'paragraph order mismatch')
    # A table row is read with its header row, which may name the institution of each column.
    naming = dict(statements)
    for p in candidate['paragraphs']:
        if blocks[p['id']]['kind'] == 'table':
            header = ' '.join(blocks[p['id']]['rows'][0])
            naming.update({uid: header + ' ' + statements[uid] for uid in p['unit_ids']})
    unnamed = [f'{uid} cites {eid} from {evidence[eid]["original_institution"]}'
               + (f' relayed by {relay(evidence[eid])}' if relay(evidence[eid]) else '')
               for uid, refs in units.items() for eid in sorted(refs)
               if nonempty(evidence[eid].get('original_institution'))
               and not (names_institution(naming[uid], evidence[eid]['original_institution'], evidence[eid]['quote'])
                        and (not relay(evidence[eid])
                             or names_institution(naming[uid], relay(evidence[eid]), evidence[eid]['quote'])))]
    require(not unnamed, 'each claim must name the original institution of its cited evidence and the citing '
            'report of a relayed figure; keep different institutions in separately attributed claims: '
            + '; '.join(unnamed))
    claim_errors = []
    aliases = institution_index(evidence)
    indicators = {metric for row in evidence.values() if len(metric := fact_text(row.get('indicator'))) >= 2}
    for uid, refs in units.items():
        try:
            validate_attributed_clauses(statements[uid], [evidence[eid] for eid in refs], aliases, indicators, uid)
            validate_claim_support(statements[uid], refs, evidence, uid)
        except ValueError as exc:
            claim_errors.append(str(exc))
    # Report every failing sentence together so one bounded repair can correct the whole section.
    require(not claim_errors, '; '.join(claim_errors))
    validate_sections(document, candidate['paragraphs'],
                      {uid: (statements[uid], refs) for uid, refs in units.items()}, evidence,
                      body_only=body_only)
    # A no-evidence/no-inclusion result is explicit, not a fabricated factual paragraph.
    review = candidate['review']
    validate_review(review)
    strings(candidate['limitations'], 'limitations', allow_empty=True)
    zh = task['language'].lower().startswith('zh')
    covered = covered_evidence(candidate['units'], evidence)
    limitations, reconciled_review = reconcile_review(candidate['limitations'], review, covered, evidence)
    recorded = {text.removeprefix(REVIEW_PREFIX) for text in candidate['limitations'] if text.startswith(REVIEW_PREFIX)}
    require(set(review['unresolved']) <= recorded,
            'unresolved semantic review does not match current body disclosures')
    disclosed = disclosed_limitations(limitations, dispositions, evidence, zh, covered)
    require(finalizing or candidate['limitations'] == disclosed,
            'limitations must disclose exactly the current important omissions')
    included = {eid for eid, d in dispositions.items() if d['status'] != 'omitted'}
    if body_only:
        require(candidate['abstract'] == '', 'section body must not contain an abstract')
    else:
        try:
            validate_abstract(candidate['abstract'], included, evidence)
        except ValueError as exc:
            raise InvalidAbstract(str(exc)) from exc
    important={eid for eid,d in dispositions.items() if d['important']}
    require(not important or bool(important & included), 'all important evidence omitted; revise task scope or candidate')
    tree = document['tree']
    validate_publication(candidate, document['text'], evidence, included)
    validate_paragraph_lengths(candidate, document, evidence, zh)
    candidate['limitations'] = disclosed
    candidate['review'] = reconciled_review
    metric = 'han_characters' if task['language'].lower().startswith('zh') else 'words'
    count = count_length('\n'.join(line for b in blocks.values() for line in block_lines(b)), metric)
    omitted = {eid for eid, d in dispositions.items() if d['status'] == 'omitted'}
    return {'body_length': {'metric': metric, 'count': count}, 'evidence_count': len(evidence),
            'disposition_count': len(dispositions), 'disposition_coverage': 1.0 if evidence else None,
            'important_count': len(important), 'important_included_count': len(important & covered),
            'important_inclusion_rate': len(important & covered) / len(important) if important else None,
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
        for key in ('author', 'short_author', 'publisher'):
            require(not r.get(key) or valid_source_name(r[key]), 'invalid institution in reference ' + key)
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
            row = evidence[eid]
            for key in ('original_institution', 'attribution'):
                institution = known(row.get(key))
                require(not institution or all(valid_source_name(name) for name in institution.split('、')),
                        'invalid cited institution in evidence: ' + eid)
            if release := release_date(row.get('publication_date'), eid):
                require(d and (d.startswith(release) or release.startswith(d)), 'reference date conflicts with evidence: ' + eid)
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


REVIEW_PREFIX = 'AI 复核未决，待研究者复核：'
# Publications marked with this format mirror their open review findings in review.unresolved.
REVIEW_DISCLOSURE = 'reconciled'
ABSENCE = re.compile(r'(?:未提供|缺少|缺乏|没有)([^。；;]{2,90}?)(?:的)?(?:直接)?(?P<kind>数据|证据)')
# Evidence that itself reports the gap (资本充足率数据尚未公布) does not supply what is missing.
UNAVAILABLE = re.compile(r'未公布|尚未(?:公布|发布|披露)|未披露|未发布|没有(?:公布|数据)|缺乏数据|无法获得|不可得')
MISSING_ASSERTION = re.compile(r'重要遗漏|遗漏清单|漏掉|正文(?:没有|未列出|未纳入)')


def without_internal(text):
    """Drop only the sentences that carry internal wording; an empty result means nothing reader-facing is left."""
    if not INTERNAL_PROSE.search(text):
        return text
    # Zero-width cuts keep each English sentence's leading space, so dropping one keeps the others spaced.
    return ''.join(sentence for sentence in re.split(r'(?<=[。！？])|(?<=[.!?])(?=\s)', text)
                   if sentence and not INTERNAL_PROSE.search(sentence)).strip()


def supplies(row, topic, kind):
    """The covered row answers a disclosed gap: any finding on the topic for missing evidence, but for
    missing data a figure bound to that topic, by its indicator or by the quote clause stating the value."""
    if kind != '数据':
        return topic in row['summary'] or topic in row['quote']
    literal = row.get('value_literal')
    # A qualitative cell (小幅增长) keeps its literal but has no validated number to supply.
    if not nonempty(literal) or row.get('value') is None:
        return False
    if indicator := known(row.get('indicator')):
        return topic in indicator
    # The atom's own anchor picks the occurrence; without a verifiable anchor the gap stays disclosed.
    if not (isinstance(row.get('value_start'), int) and isinstance(row.get('quote_start'), int)):
        return False
    at = row['value_start'] - row['quote_start']
    if row['quote'][at:at + len(literal)] != literal:
        return False
    return topic in clause_around(row['quote'], at, at + len(literal))


def reconcile_review(limitations, review, covered, evidence):
    """Derive current advisory findings from the same disclosures the review page reads."""
    kept, unresolved = [], []
    for text in strings(limitations, 'limitations', allow_empty=True):
        if not (text := without_internal(text)):
            continue
        if text.startswith(REVIEW_PREFIX):
            finding = text.removeprefix(REVIEW_PREFIX)
            if MISSING_ASSERTION.search(finding):
                # The identified omission precedes any comparison with what was already in the body.
                omission = re.split(r'[；;。]|虽然|但正文', finding, maxsplit=1)[0]
                refs = set(re.findall(EID, omission))
                if not refs:
                    refs = set(re.findall(EID, finding))
                if refs and refs <= covered:
                    continue
            unresolved.append(finding)
        elif not text.startswith(tuple(OMISSION_PREFIX.values())) and (gap := ABSENCE.search(text)):
            subject = re.sub(r'^[\d年月—–至\s-]+|(?:的)?(?:风险|直接)$', '', gap[1])
            topics = [word for word in re.split(r'[、和与及]', subject) if len(word) >= 2]
            relevant = [row for eid, row in evidence.items()
                        if eid in covered and row.get('relevance') in {'direct', 'necessary_context'}
                        and not period_conflict(gap[1], row)
                        and not UNAVAILABLE.search(row['summary'] + row['quote'])]
            if topics and all(any(supplies(row, topic, gap['kind']) for row in relevant) for topic in topics):
                continue
        kept.append(text)
    return list(dict.fromkeys(kept)), {**review, 'unresolved': list(dict.fromkeys(unresolved))}
# Schema words and reviewer IDs that AI review notes borrow from the synthesis contract.
READER_TERMS = (
    (re.compile(r'peer_sections'), '同主题段落'),
    (re.compile(r'(?<![A-Za-z_])claims?(?![A-Za-z_])'), '论断'),
    (re.compile(r'(?<![A-Za-z_])notes?(?![A-Za-z_])'), '附注'),
    (re.compile(r'(?<![A-Za-z0-9_])A(\d+)(?![A-Za-z0-9_])'), r'原文核对意见\1'),
    (re.compile(r'(?<![A-Za-z0-9_])B(\d+)(?![A-Za-z0-9_])'), r'推理审查意见\1'),
    (re.compile(r'(?<![A-Za-z0-9_])P0*(\d+)(?![A-Za-z0-9_])'), r'第\1段'),
)
# Quoted source text is reproduced verbatim, never rewritten.
QUOTED = re.compile(r'(“[^”]*”|「[^」]*」|‘[^’]*’|"[^"]*")')
PRESCRIPTION = re.compile(r'^(?:应当?|建议|需要|需|须|宜|请|可改为|改为|Should|Recommend)')
# A trailing repair clause: "…，属口径矛盾，应统一为…" keeps the defect and drops the instruction.
PRESCRIPTION_CLAUSE = re.compile(r'[，；,;]\s*(?:应当?|建议|需要|需|须|宜|请|可改为|改为)')
# Reader-facing limitation topics, matched in order; unmatched limitations are data gaps.
LIMITATION_TOPICS = (
    (re.compile(r'^(?:本节|本稿|本文|本报告|本综合|「[^」]+」一节)(?:仅|只)|仅依据|冻结(?:的)?(?:资料|材料)|only the supplied|frozen', re.I),
     ('范围说明', 'Scope')),
    (re.compile(r'口径|可比|比较|合并|平均|排序|换算|裁决|并列|compar|averag|combin', re.I),
     ('口径与可比性', 'Comparability')),
    (re.compile(r'年份|时点|期间|月度|季度|发布时间|日期|未标明|未注明|period|date|year', re.I),
     ('时间与期间', 'Periods and dates')),
    (re.compile(r'转引|署名|作者|归属|引文|节选|attribut|quot', re.I),
     ('来源与归属', 'Sources and attribution')),
)
OTHER_TOPIC = ('数据缺口与不确定性', 'Data gaps and uncertainty')
OMITTED_TOPIC = ('未纳入的重要证据', 'Important evidence omitted')
REVIEW_TOPIC = ('AI 复核未决意见（研究者确认交付时已知）', 'Open AI review findings (known at delivery)')
PROCESS_TOPIC = ('综合过程说明', 'Synthesis process')


def reader_terms(text):
    """Replace contract and reviewer terms outside quoted source text."""
    pieces = QUOTED.split(text)
    for index in range(0, len(pieces), 2):
        for pattern, replacement in READER_TERMS:
            pieces[index] = pattern.sub(replacement, pieces[index])
    return ''.join(pieces)


def finding_text(text):
    """The defect a review finding describes, without the reviewer's repair instructions."""
    sentences = [s for s in re.split(r'(?<=[。！？])', text) if s.strip()]
    kept = [defect_clauses(s) for s in sentences if not PRESCRIPTION.match(s.strip())]
    return ''.join(kept or sentences).strip()


def defect_clauses(sentence):
    """The sentence up to its first repair clause outside quoted source text."""
    pieces = QUOTED.split(sentence)
    offset = 0
    for index, piece in enumerate(pieces):
        if index % 2 == 0 and (match := PRESCRIPTION_CLAUSE.search(piece)):
            end = re.search(r'[。！？]\s*$', sentence)
            return sentence[:offset + match.start()] + (end[0].strip() if end else '')
        offset += len(piece)
    return sentence


ID_RUN = re.compile(EID + r'(?:\s*[、,/]\s*' + EID + r')*')


def located(text, locate):
    """Reader text with each run of evidence IDs replaced by its distinct source positions."""
    def positions(run):
        return '、'.join(dict.fromkeys(locate(eid) for eid in re.findall(EID, run[0])))
    return ID_RUN.sub(positions, text)


def limitation_groups(limitations, notices, locate, zh):
    """Group limitations by topic for the reader; evidence IDs become source positions."""
    language = 0 if zh else 1
    groups = {}
    for text in limitations:
        if text.startswith(OMISSION_PREFIX[zh]):
            topic, text = OMITTED_TOPIC, text[len(OMISSION_PREFIX[zh]):]
        elif text.startswith(REVIEW_PREFIX):
            topic, text = REVIEW_TOPIC, finding_text(text[len(REVIEW_PREFIX):])
            if zh:
                text = reader_terms(text)
        else:
            topic = next((labels for pattern, labels in LIMITATION_TOPICS if pattern.search(text)), OTHER_TOPIC)
        text = located(text, locate)
        groups.setdefault(topic, []).append(text if text.endswith(('。', '！', '？', '.', '!', '?'))
                                            else text + ('。' if zh else '.'))
    if notices:
        groups[PROCESS_TOPIC] = list(notices)
    order = [labels for _, labels in LIMITATION_TOPICS] + [OTHER_TOPIC, OMITTED_TOPIC, REVIEW_TOPIC, PROCESS_TOPIC]
    return [dict(topic=topic[language], items=list(dict.fromkeys(groups[topic]))) for topic in order if topic in groups]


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
        number = re.fullmatch(r'([+\-−]?\d+(?:\.\d+)?)[%％]', row.get('value_literal') or '')
        if not institution or not number or not row.get('geography') or not row.get('reference_period'):
            continue
        scope = (row['source'], row['geography'], row['reference_period'], Decimal(number[1].replace('−', '-')))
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


def render_publication(candidate, document, evidence, task, snapshot):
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
    notices.append('依据检索快照综合，来源主张未经独立事实核查。' if zh else 'Based on the retrieval snapshot; source claims not independently fact-checked.')
    limitations = limitation_groups(candidate['limitations'], list(dict.fromkeys(notices)), locate, zh)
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


def finish(project, run):
    final, work = run_paths(project, run, 'synthesize')
    require(not final.exists() and work.is_dir(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    require(request.get('schema_version') == SCHEMA and request.get('skill_version') == VERSION and request.get('run') == run, 'unsupported/mismatched prepared run')
    task = task_config(request['task'])
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(snapshot == request['input'], 'upstream changed since prepare; create new run')
    information.validate_context(request.get('verification', {}), evidence)
    validate_source_context(request.get('source_context', {}), evidence)
    if request.get('increments') and request['increments'] != increments.context(project, request['input']['retrieve_run'], evidence):
        raise ValueError('frozen increment context changed')
    candidate = read_json(work / 'candidate.json')
    markdown = read_bytes(work / 'candidate.md').decode('utf-8')
    document = parse_document(markdown, zh=task['language'].lower().startswith('zh'))
    stats = validate_candidate(candidate, document, evidence, task, finalizing=True)
    synthesis_status = 'passed' if candidate['review']['method'] == 'independent_context' else 'provisional'
    status = min((snapshot['retrieval_status'], synthesis_status), key=('blocked', 'provisional', 'passed').index)
    md, page, publication = render_publication(candidate, document, evidence, task, snapshot)
    output = md.encode('utf-8')
    page = page.encode('utf-8')
    usage_path = work / 'usage.json'
    usage = load_record(usage_path) if usage_path.is_file() else {}
    result = {**request, **{k: candidate[k] for k in ('abstract','units','dispositions','paragraphs','review','limitations')},
              'review_disclosure': REVIEW_DISCLOSURE, 'publication': publication, 'audit': {'status': status, 'synthesis_status': synthesis_status,
              'structural_status': 'passed', 'semantic_review': 'host_reported', 'source_truth': 'unverified',
              **stats, **usage, 'markdown_hash': digest(output), 'html_hash': digest(page)}}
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
    for name in ('request.json','candidate.json','candidate.md','usage.json'):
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
    fields(result, ('schema_version','skill_version','run','input','task','abstract','units','dispositions','paragraphs','review','limitations','publication','audit'), ('verification','increments','source_context','review_disclosure'), label='publication')
    information.validate_context(result.get('verification', {}), evidence)
    validate_source_context(result.get('source_context', {}), evidence)
    if result.get('increments') and result['increments'] != increments.context(project, original, evidence):
        raise ValueError('frozen increment context changed')
    require(isinstance(result['dispositions'],dict) and set(result['dispositions'])==set(evidence), 'published disposition coverage mismatch')
    audit = result['audit']
    validate_review(result['review'])
    if 'review_disclosure' in result:
        require(result['review_disclosure'] == REVIEW_DISCLOSURE, 'unsupported review disclosure format')
        require(result['review']['unresolved'] == [text.removeprefix(REVIEW_PREFIX) for text in result['limitations']
                                                   if text.startswith(REVIEW_PREFIX)],
                'unresolved semantic review does not match current body disclosures')
    else:
        # Earlier publications disclosed open findings only in limitations and kept review.unresolved empty.
        require(result['review']['unresolved'] == [], 'legacy publication with unresolved semantic review')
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
    obj = read_json(path)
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
        return operation(args.project,args.retrieve_run,args.run,read_json(args.task))
    return cli_result(operation)


if __name__ == '__main__':
    sys.exit(main())
