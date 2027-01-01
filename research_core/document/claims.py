"""Document claims: claim grouping, the abstract and logic-tree rules and draft field access."""
import html
import re

from research_core.common import distinct_contexts, fields, nonempty
from research_core.document.syntax import CELL_SEPARATOR, CITE, EID, GROUP, NOTE, check_inline_syntax, require, strings, substantive
from research_core.document.attribution import validate_claim_support
from research_core.document.values import md_literal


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
                    rows.append(CELL_SEPARATOR.join([*pending,cell]))
                    pending=[]
                elif cell.strip():
                    pending.append(cell)
            require(not pending, 'uncited trailing table cell: '+label)
    elif block['kind'] in {'ol','ul'}:
        rows=[text for _,text in block['items']]
    else:
        rows=block['lines']
    return [group for row in rows for group in claim_groups(row,label)]


def validate_abstract(text, included, evidence, units=()):
    """Abstract repeats body-supported claims; never contributes to body coverage.

    A sentence may restate a value a body unit calculated when it cites that calculation's operands.
    """
    require(isinstance(text, str), 'abstract must be a string')
    if not text:
        return  # A completely withheld abstract is disclosed in limitations.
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
    check_inline_syntax(plain)
    for paragraph in paragraphs:
        for statement, cited in claim_groups(paragraph, 'abstract'):
            calculations = [formula for unit in units for formula in unit.get('calculations', ())
                            if {operand['evidence_id'] for operand in formula['operands']} <= set(cited)]
            validate_claim_support(statement, cited, evidence, 'abstract', calculations=calculations)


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
    md.extend('  '*(n['level']-1)+'- '+md_literal(n['title']) for n in nodes)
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
    require(nonempty(value), 'invalid plain text: ' + label)
    value = re.sub(r'\[(?:' + EID + r'|!N\d+)\]|@E\d+\b|\b' + EID + r'\b', '', value)
    value = re.sub(r'\s*[\r\n]+\s*', ' ', value).strip()
    if not value and label == 'table cell':
        return '—'
    require(nonempty(value), 'invalid plain text: ' + label)
    return value


def markdown_text(text):
    """Keep model text literal within the generated Markdown structure."""
    text = html.escape(text, quote=False)
    for char, escaped in (('[', '&lbrack;'), (']', '&rbrack;'), ('*', '&ast;'),
                          ('`', '&grave;'), ('_', '&lowbar;'), ('|', r'\|')):
        text = text.replace(char, escaped)
    return text
