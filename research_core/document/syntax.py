"""Document syntax: shared patterns, text helpers and the parser for the cited markdown structure."""
import re

from research_core.common import nonempty


VERSION = '0.5.3'


SCHEMA = 'synthesis-11'


# A tab keeps adjacent table cells apart: the number grammar groups digits across spaces (1 307).
CELL_SEPARATOR = '\t'


METHODS = {'thematic', 'chronological', 'comparative', 'viewpoint', 'mechanism', 'theoretical'}


EID = r'E[0-9a-f]{24}'


# Omission reason of evidence whose repeated sentence was deleted in favour of another sentence.
DUPLICATE_PREFIX = {True: '重复内容：与', False: 'Duplicate of '}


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
    require(not re.search(r'[（(][^()（）\n]*[,，]\s*(?:[12]\d{3}[a-z]?|n\.d\.)(?!\s*年)(?=[\s;；,，)）])[^()（）\n]*[)）]|[\[［]\s*\d+(?:\s*[,，、–—-]\s*\d+)*\s*[\]］]', text, re.I),
            'manual citation not allowed in ' + label)


OMISSION_PREFIX = {True: '未纳入重要证据：', False: 'Important evidence omitted: '}
# Program notices for units the model gave that the source does not print.
UNIT_PREFIX = {True: '单位待核：', False: 'Unit to verify: '}


ID_RUN = re.compile(EID + r'(?:\s*[、,/]\s*' + EID + r')*')
