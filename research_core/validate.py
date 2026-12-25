"""Deterministic quality gate; no inference of relevance, truth or model independence."""
import re, unicodedata, math
from research_core.information import IDENTITY_FIELDS, source_id
from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal
from datetime import date
from pathlib import Path
from research_core.common import (PARSE_VERSIONS, RETRIEVE_VERSION, TAXONOMY_VERSION, WEB_TEXT_CAPTURE_KINDS,
                    canonical, digest, key, nonempty, parser_backend, fields, sequence, distinct_contexts, validate_web_metadata, visual_location, supported_parse_version)

# The same normative table supplies both the model's rules and the allowed classes.
TAXONOMY_PROMPT = ((Path(__file__).resolve().parents[1] / 'skills' / 'research-retrieve' / 'references' / 'taxonomy.md')
                   .read_text(encoding='utf-8').split('## 存储与验收',1)[0])


def taxonomy_table():
    section=TAXONOMY_PROMPT.split('## 六类及二级分类',1)[1].split('## 优先判定',1)[0]
    rows=[line for line in section.splitlines() if line.startswith('|')]
    result={}
    for line in rows[2:]:
        primary,subtype,boundary=(cell.strip() for cell in line.strip('|').split('|'))
        children=result.setdefault(primary,[])
        if not primary or not subtype or not boundary or subtype in children:
            raise ValueError('invalid taxonomy table row')
        children.append(subtype)
    if len(result)!=6 or sum(map(len,result.values()))!=26:
        raise ValueError('invalid taxonomy-1 table size')
    return {name:tuple(children) for name,children in result.items()}


TAXONOMY = taxonomy_table()
# One numeric grammar for both audit and validation. Grouped thousands are indivisible.
NUM = r'[+\-−]?(?:\d{1,3}(?:[,，]\d{3})+|\d+)(?:[.．]\d+)?'
NUMBER = rf'{NUM}(?:\s*[-—–]\s*{NUM})?'
NUMBER_PARTS = re.compile(rf'({NUM})(?:\s*[-—–]\s*({NUM}))?')
VALUE = re.compile(NUMBER)
PERCENT_RANGE = re.compile(rf'({NUM})\s*[%％]\s*[-—–]\s*({NUM})\s*[%％]')
UNITS = ('个百分点','万亿迪拉姆','亿迪拉姆','亿美元','万桶','基点','迪拉姆','美元','%','％','家','份','天','次','桶','万元','亿元','元','吨','人','倍','万','亿')
# A compound unit is printed as unit/measure (迪拉姆/升, 美元/桶, 元/千瓦时). Chinese text has no word
# boundary after the measure, so measure words are listed; an unlisted one still fails as partial.
MEASURES = ('百万英热单位','平方公里','平方米','立方米','千瓦时','公里','千米','公顷','小时','季度','公斤','千克',
            '盎司','加仑','家庭','人次','日元','欧元','英镑','港元','升','克','米','亩','度','日','周','月','季','年',
            '户','股','件','辆','套','台','架','艘')
def _alternation(words):
    return '(?:'+'|'.join(map(re.escape,sorted(set(words),key=lambda word:(-len(word),word))))+')'
# A magnitude and what it counts are also one printed unit (亿吨, 万美元, 万标准箱). Only words that cannot
# be read as the start of the next one are cut here; of the single characters that is 元, 吨 and 桶, which
# the partial-unit check requires. Any other count word is read by the model (see COUNT_WORD).
COUNTED = ('百万英热单位','平方公里','平方米','立方英尺','立方米','千瓦时','标准箱','公里','千米','公顷','公斤','千克','盎司',
           '加仑','克拉','人次','人民币','美元','迪拉姆','欧元','英镑','日元','港元','澳元','加元','韩元','里亚尔','卢比',
           '卢布','泰铢')
_COUNTED_CHARS = '[元吨桶]'
MAGNITUDES = ('万亿','万','亿')
# A model unit may add one of these to a bare magnitude when the source prints it right after the number.
# Chinese has no word boundary (超2亿股权 is 亿, not 亿股), so the program never adds one to a numerator.
COUNT_WORD = re.compile(r'家庭|[个户辆套架艘件股份张座倍人家名次项台间头只升度亩米]')
_MAGNITUDE_UNIT = '(?:万亿|万|亿)(?:'+_alternation(COUNTED)+'|'+_COUNTED_CHARS+')'
# A denominator magnitude (12家/万人, 5元/万股) always counts something, so its count word is part of the unit.
_DENOMINATOR = ('(?:万亿|万|亿)(?:'+_alternation(COUNTED)+'|'+COUNT_WORD.pattern+'|'+_COUNTED_CHARS+')'
                '|'+_alternation(UNITS+MEASURES))
_UNIT = '(?:'+_MAGNITUDE_UNIT+'|'+_alternation(UNITS)+')(?:[/／](?:'+_DENOMINATOR+'))*'
UNIT = re.compile(_UNIT)
_BOUNDARY = r'(?<![\d.．+−-])(?<!\d[,，])'
_UNIT_NUMBER = NUMBER+r'\s*'+_UNIT
PAT = re.compile(_BOUNDARY+rf'(?:{PERCENT_RANGE.pattern}|{_UNIT_NUMBER}|{NUMBER}\s+(?i:percent)\b)')


def unit_bearing(token):
    """A number with a measurement unit is a substantive value; only bare labels such as years may be disposed."""
    return isinstance(token, str) and bool(PAT.fullmatch(token.strip()))


def printed_value(literal):
    """Return the source magnitude or range and its printed suffix."""
    percent = PERCENT_RANGE.fullmatch(literal)
    if percent:
        return '—'.join(percent.groups()), '%'
    match = VALUE.search(literal)
    return (match.group(), literal[match.end():].strip()) if match else (None, '')
FRACTIONS={'三分之一':'1/3','三分之二':'2/3','四分之一':'1/4','四分之三':'3/4','二分之一':'1/2'}
_FRACTION_DIGITS = r'\d零〇一二两三四五六七八九十百千万亿'
FRACTION_PATTERN = re.compile(rf'(?<![{_FRACTION_DIGITS}])(?:' + '|'.join(map(re.escape, FRACTIONS))
                              + rf')(?![{_FRACTION_DIGITS}])')

def normalize_number(value):
    return unicodedata.normalize('NFKC',value).replace('−','-').replace(',','').replace(' ','')

EVIDENCE_FIELDS={'location', 'publication_date', 'information_subtype', 'web_source', 'unit', 'value', 'basis', 'source', 'attribute_tags', 'quote', 'indicator', 'status', 'value_literal', 'chunk_id', 'qualifier', 'report_label', 'id', 'value_start', 'geography', 'classification_reason', 'original_institution', 'summary', 'relation_anchors', 'quote_start', 'source_hash', 'information_type', 'taxonomy_version', 'reference_period', 'event_time', 'value_min', 'value_max', 'value_direction', 'report_title'}

ATOM_VERSION = 'atom-1'


def numeric_meaning(atom):
    """Conservative direction/type of the exact source occurrence; never change its value."""
    quote, literal = atom.get('quote'), atom.get('value_literal')
    start, offset = atom.get('value_start'), atom.get('quote_start')
    if not isinstance(quote, str) or not isinstance(literal, str) or not literal or type(start) is not int or type(offset) is not int:
        return None
    pos = start - offset
    if pos < 0 or quote[pos:pos+len(literal)] != literal:
        return None
    left = re.split(r'[。；;！？!?，,]', quote[max(0, pos-80):pos])[-1]
    if re.search(r'未|没有|并非|不曾|不再|\b(?:not|never|no)\b', left, re.I):
        return None
    # Only the immediately governing expression is eligible.
    qualifier = r'(?:约|近|大约|超过|不足|至少|至多|逾|了|\s)*'
    english = r'(?:\s+(?:by|about|approximately|over|at least|at an annual rate of|at a rate of))*\s*'
    if re.search(r'(?:下降|下跌|减少|收缩|降低|负增长)' + qualifier + r'$', left) or re.search(r'\b(?:decreased|declined|fell|dropped|contracted|shrank)' + english + r'$', left, re.I):
        direction = 'down'
    elif re.search(r'(?:增长|上升|上涨|增加|扩大|提高)' + qualifier + r'$', left) or re.search(r'\b(?:increased|grew|rose|expanded|climbed)' + english + r'$', left, re.I):
        direction = 'up'
    elif re.search(r'(?:为|达到|等于|录得|维持在)' + qualifier + r'$', left) or re.search(r'\b(?:was|were|is|stood at|reached|equaled)' + english + r'$', left, re.I):
        direction = 'level'
    else:
        return None
    # A change in the growth rate is distinct from growth of the underlying level.
    rate = bool(re.search(r'增速|增长率|变化率|\bgrowth rate\b|\brate of growth\b', left, re.I))
    sign = normalize_number(literal)[:1]
    if (direction == 'up' and sign == '-') or (direction == 'down' and sign == '+'):
        return None
    return direction, rate



def evidence_id(e):
    scope = [ATOM_VERSION, e['source'], e['source_hash']]
    return 'E'+key([scope,e['chunk_id'],e['quote'],e.get('quote_start'),e.get('value_start'),e['summary']])[:24]

def locate(text, quote, quote_start):
    if not nonempty(quote):
        raise ValueError('empty quote')
    if type(quote_start) is not int:
        raise ValueError('explicit quote_start required')
    if quote_start<0 or text[quote_start:quote_start+len(quote)]!=quote:
        raise ValueError('missing or ambiguous quote')
    return quote_start,quote_start+len(quote)

def check_classification(e):
    p=e.get('information_type')
    s=e.get('information_subtype')
    errs=[]
    if p not in TAXONOMY: errs.append('missing/invalid primary class')
    if s not in TAXONOMY.get(p,()): errs.append('missing/invalid subtype')
    if e.get('taxonomy_version')!=TAXONOMY_VERSION: errs.append('taxonomy version mismatch')
    if not nonempty(e.get('classification_reason')): errs.append('missing classification reason')
    tags=e.get('attribute_tags')
    if not isinstance(tags,list) or not all(nonempty(t) for t in tags) or len(set(tags))!=len(tags): errs.append('invalid attribute tags')
    return errs

def bundle_fields(bundle):
    fields(bundle, ('atom_version','parse_checksum','retrieval_version','review_method',
                    'review_provenance','evidence','reviews'), label='bundle')
    fields(bundle['review_provenance'], ('origin',), ('scope','first_context','second_context','protocol'), 'review provenance')
    for e in sequence(bundle['evidence'],'evidence'):
        if not isinstance(e,dict): raise ValueError('invalid evidence object')
        for anchor in sequence(e.get('relation_anchors',[]),'relation anchors'):
            fields(anchor, ('chunk_id','quote','quote_start'), label='relation anchor')
    for r in sequence(bundle['reviews'],'reviews'):
        fields(r, ('chunk_id','first_pass','second_pass','final_ids','numeric_dispositions',
                   'unresolved'), ('resolution','rejected_candidates','review_receipt'), 'review')
        for name in ('first_pass','second_pass'):
            fields(r[name], ('decision','candidates','reason'), label=name)
        for n in sequence(r['numeric_dispositions'],'numeric dispositions'):
            fields(n, ('start','end','token','decision','reason'), label='numeric disposition')
        for c in sequence(r.get('rejected_candidates',[]),'rejected candidates'):
            fields(c, ('id','summary','quote','quote_start','decision','reason'), ('replacement_ids',), 'rejected candidate')
            if 'replacement_ids' in c and c['decision']!='replace': raise ValueError('unexpected replacement IDs')
        sequence(r['unresolved'],'unresolved')


def validate_confirmation(confirmation):
    """A researcher's recorded decision to continue without the listed unparsed content."""
    fields(confirmation, ('confirmed_issues','confirmed_at'), label='parse confirmation')
    issues = sequence(confirmation['confirmed_issues'], 'confirmed issues')
    if not issues or not all(nonempty(x) for x in issues) or not nonempty(confirmation['confirmed_at']):
        raise ValueError('invalid parse confirmation')

def validate_parse(doc):
    fields(doc, ('source','source_hash','size','backend','parse_version','adapter_hash','parse_status','issues','chunks','visuals'), ('web','confirmation'), 'parsed document')
    if type(doc['size']) is not int or doc['size']<0: raise ValueError('invalid document size')
    if 'web' in doc and doc['backend']!='web': raise ValueError('unexpected web provenance')
    for visual in sequence(doc['visuals'],'visuals'):
        fields(visual, ('location','media','media_hash','resolved'), ('method','review_note','status'), label='visual')
        if not all(nonempty(visual[k]) for k in ('location','media')) or not isinstance(visual['media_hash'],str) or not re.fullmatch(r'sha256:[0-9a-f]{64}',visual['media_hash']) or type(visual['resolved']) is not bool: raise ValueError('invalid visual identity/status')
        if visual['resolved'] and (visual.get('status') not in ('transcribed','no_research_text') or visual.get('method') not in ('visual_transcription','ocr_reviewed') or not nonempty(visual.get('review_note'))): raise ValueError('missing visual review')
        if doc['parse_status']=='parsed' and not visual['resolved']: raise ValueError('unresolved visual in complete parse')
    if len({v['location'] for v in doc['visuals']})!=len(doc['visuals']): raise ValueError('duplicate visual location')
    if not supported_parse_version(doc.get('backend'),doc.get('parse_version')): raise ValueError('parse version mismatch')
    if not nonempty(doc.get('source')) or not re.fullmatch(r'sha256:[0-9a-f]{64}',str(doc.get('source_hash'))) or not re.fullmatch(r'[0-9a-f]{64}',str(doc.get('adapter_hash'))): raise ValueError('missing document identity')
    if doc['backend']!=parser_backend(doc['source']): raise ValueError('backend/source mismatch')
    if doc.get('parse_status') not in ('parsed','partial','failed'): raise ValueError('invalid parse status')
    chunks=sequence(doc['chunks'],'chunks')
    issues=sequence(doc['issues'],'issues')
    if not all(nonempty(x) for x in issues): raise ValueError('invalid parse issues')
    seen=set()
    locs=set()
    if doc['parse_status']=='parsed' and (not chunks or issues): raise ValueError('inconsistent complete parse')
    if 'confirmation' in doc:
        validate_confirmation(doc['confirmation'])
        if doc['parse_status']!='parsed': raise ValueError('unapplied parse confirmation')
    if doc['parse_status']!='parsed' and not issues: raise ValueError('incomplete parse requires issues')
    if (doc['parse_status']=='failed' and chunks) or (doc['parse_status']=='partial' and not chunks): raise ValueError('inconsistent incomplete parse')
    kinds={'docx':{'heading','paragraph','table_row','visual_transcription'},'text':{'heading','line','csv_row','tsv_row'},'web':{'heading','paragraph','table_caption','table_row','footnote','visual_text'},'pdf-local':{'text_block','csv_row'},
           'html-local':{'heading','paragraph','csv_row'},'xlsx-local':{'csv_row'}}[doc['backend']]
    for c in chunks:
        fields(c, ('chunk_id','location','kind','text','text_hash'), ('page','bbox') if doc['backend']=='pdf-local' else (), 'chunk')
        if not all(nonempty(c[k]) for k in ('location','kind','text')) or c['kind'] not in kinds: raise ValueError('invalid chunk fields')
        loc=c['location']
        h=digest(c['text'].encode())
        cid='CH'+key([doc['source'],doc['source_hash'],loc,h])[:24]
        if c['chunk_id']!=cid or c['text_hash']!=h or cid in seen or loc in locs: raise ValueError('invalid parsed chunk')
        seen.add(cid)
        locs.add(loc)
    visual_groups=defaultdict(list)
    for c in chunks:
        if c['kind']=='visual_transcription':
            visual_groups[visual_location(c['location'])].append(c)
            if len(list(visual_segments(c['text'])))!=1:
                raise ValueError('oversized visual transcription must be split')
    if set(visual_groups)!={v['location'] for v in doc['visuals'] if v['resolved'] and v.get('status')=='transcribed'}:
        raise ValueError('visual transcription/record mismatch')
    for loc,group in visual_groups.items():
        if len(group)==1 and group[0]['location']==loc:
            continue
        start=0
        for c in group:
            end=start+len(c['text'])
            if c['location']!=f'{loc}/chars {start+1}-{end}':
                raise ValueError('non-contiguous visual segments')
            start=end
    if doc['backend']=='web' and doc['parse_status']!='failed':
        web=doc.get('web')
        validate_web_metadata(web)
        if doc['parse_status']=='parsed' and web['capture_kind'] not in WEB_TEXT_CAPTURE_KINDS: raise ValueError('incomplete web provenance')
    if doc['backend']=='pdf-local':
        for c in chunks:
            bbox=c.get('bbox')
            page=c.get('page')
            if type(page) is not int or page<1: raise ValueError('invalid PDF page')
            if not isinstance(bbox,list) or len(bbox)!=4 or any(type(x) not in (int,float) or not math.isfinite(x) for x in bbox) or bbox[0]>bbox[2] or bbox[1]>bbox[3]: raise ValueError('invalid PDF coordinates')
    return doc

PDF_CELL_NUMBER = rf'{NUM}(?:\s?[%％])?'
PDF_DATA_CELL = re.compile(
    rf'{PDF_CELL_NUMBER}(?:(?:[ \t]*-[ \t]+|[ \t]*[–—][ \t]*|-){PDF_CELL_NUMBER})?'
)
PDF_YEAR_HEADER = re.compile(r'(?:(?P<label>\D+?)\s+)?(?P<years>\d{4}[A-Za-z]?(?:[ \t]+\d{4}[A-Za-z]?){2,})')
PDF_PERCENT = r'(?:(?:percentages?|percent)(?![ \t]+points?\b)|[%％])(?=\W|$)'
PDF_PERCENT_NOTE = re.compile(
    rf'\b(?:all\s+)?(?:table\s+)?values\s+(?:are\s+)?(?:in\s+)?{PDF_PERCENT}'
    rf'|\bunits?\s*[:：]\s*{PDF_PERCENT}'
    r'|单位\s*[:：]\s*(?:百分比|[%％])', re.I
)


def pdf_row_cells(line):
    """Read a label followed by a run of numeric columns, retaining range cells."""
    label = re.match(r'\s*\D+?(?=[ \t]+[+\-−]?\d)', line)
    if not label:
        return []
    matches = list(PDF_DATA_CELL.finditer(line, label.end()))
    if len(matches) < 3:
        return []
    end = label.end()
    for match in matches:
        if not re.fullmatch(r'[ \t]+', line[end:match.start()]):
            return []
        end = match.end()
    if line[end:].strip():
        return []
    return matches


def pdf_table_unit(chunk, start, end, chunks):
    """Find the declaration of the contiguous, same-page table containing this cell."""
    if chunk['kind'] != 'text_block':
        return None
    page = chunk.get('page')
    previous = []
    for block in chunks:
        if block.get('page') != page:
            continue
        offset = 0
        for raw_line in block['text'].splitlines(keepends=True):
            line = raw_line.rstrip('\r\n')
            if block['chunk_id'] == chunk['chunk_id'] and offset <= start < offset+len(line):
                cells = pdf_row_cells(line)
                if not any(offset+m.start() <= start < end <= offset+m.end() for m in cells):
                    return None
                inline = re.search(r'[(（]\s*([%％])\s*[)）]\s*$', line[:cells[0].start()])
                if inline:
                    return dict(chunk_id=block['chunk_id'], quote=inline[1],
                                quote_start=offset+inline.start(1))
                while previous and not PDF_YEAR_HEADER.fullmatch(previous[-1][2].strip()) and len(pdf_row_cells(previous[-1][2])) == len(cells):
                    previous.pop()
                for index in (-1, -2):
                    if len(previous) < abs(index):
                        continue
                    block_id, pos, heading = previous[index]
                    header = PDF_YEAR_HEADER.fullmatch(heading.strip())
                    if not header or len(header['years'].split()) != len(cells):
                        continue
                    inline = re.search(r'[(（]\s*([%％])\s*[)）]', header['label'] or '')
                    if inline and index == -1:
                        return dict(chunk_id=block_id, quote=inline[1],
                                    quote_start=pos+heading.index(heading.strip())+inline.start(1))
                    # The whole-table note can directly precede or follow the column labels.
                    note_index = index-1 if index == -1 else -1
                    if len(previous) >= abs(note_index):
                        note_id, note_pos, note = previous[note_index]
                        if match := PDF_PERCENT_NOTE.search(note):
                            return dict(chunk_id=note_id, quote=match.group(), quote_start=note_pos+match.start())
                return None
            if line.strip():
                previous.append((block['chunk_id'], offset, line))
            offset += len(raw_line)
    return None


def numeric_cells(text,kind):
    if kind in ('csv_row','tsv_row'):
        sep=',' if kind=='csv_row' else '\t'
        # A CSV comma is a delimiter unless inside a quoted cell. Keep original offsets.
        cell=re.compile(r'(?:^|'+re.escape(sep)+r')(?P<cell>"(?:[^"]|"")*"|[^'+re.escape(sep)+r']*)')
        cells=[]
        for m in cell.finditer(text):
            value=m.group('cell'); offset=m.start('cell')
            if value.startswith('"') and value.endswith('"'): value=value[1:-1]; offset+=1
            cells.append((offset,value))
    elif kind in ('table_row','visual_text','visual_transcription'):
        cells=[(m.start(),m.group()) for m in re.finditer(r'[^|\n]+',text)]
    elif kind == 'text_block':
        cells = []
        offset = 0
        for line in text.splitlines(keepends=True):
            if matches := pdf_row_cells(line.rstrip('\r\n')):
                cells.append((offset, line[:matches[0].start()]))
                cells.extend((offset+m.start(), m.group()) for m in matches)
            else:
                cells.append((offset, line))
            offset += len(line)
    else:
        cells=[(0,text)]
    return cells

def numeric_spans(chunk):
    text=chunk['text']; kind=chunk['kind']
    cells=numeric_cells(text,kind)
    bare=kind in ('csv_row','tsv_row','table_row','visual_text','visual_transcription')
    matches=[]
    for offset,value in cells:
        found=[(m.start(),m.end(),m.group()) for m in PAT.finditer(value)]
        found.extend((m.start(),m.end(),m.group()) for m in FRACTION_PATTERN.finditer(value))
        if bare:
            m=re.fullmatch(rf'\s*({NUMBER})\s*',value)
            if m and not found: found.append((m.start(1),m.end(1),m.group(1)))
        matches.extend((offset+a,offset+b,token) for a,b,token in found)
    return sorted(matches)


PDF_GRID_ROW = re.compile(r'(page \d+/table \d+)/row (\d+)')


TABLE_UNIT_ALIASES = {
    'usd': '美元', 'us$': '美元', 'aed': '迪拉姆', 'cny': '元', 'rmb': '元', '人民币': '元',
    'eur': '欧元', 'gbp': '英镑', 'jpy': '日元', 'hkd': '港元', 'cad': '加元',
    'aud': '澳元', 'chf': '瑞士法郎', 'percent': '%', 'percentage': '%', '百分比': '%',
    'pct': '%', 'pct.': '%', '千分比': '‰', '‰': '‰',
    'us dollar': '美元', 'us dollars': '美元',
    'usd million': '百万美元', 'usd millions': '百万美元', 'million usd': '百万美元',
    'usd billion': '十亿美元', 'usd billions': '十亿美元', 'billion usd': '十亿美元',
    '百分点': '个百分点', 'percentage point': '个百分点', 'percentage points': '个百分点',
    'pp': '个百分点', 'p.p.': '个百分点',
    'basis point': '基点', 'basis points': '基点', 'bp': '基点', 'bps': '基点',
}
TABLE_HEADER_UNITS = frozenset((
    *UNITS, *TABLE_UNIT_ALIASES.values(), '万桶/日', '桶/日', '美元/桶', '迪拉姆/桶',
    '美元/升', '迪拉姆/升', '点', '指数点',
))
UNIT_IN_PARENS = re.compile(r'[(（]\s*([^()（）]+?)\s*[)）]\s*$')
TABLE_UNIT_PATTERN = '|'.join(
    re.escape(unit) for unit in sorted(TABLE_HEADER_UNITS | TABLE_UNIT_ALIASES.keys(), key=lambda unit: (-len(unit), unit))
)
UNIT_SUFFIX = re.compile(r'(?<=[\s,:，：])(' + TABLE_UNIT_PATTERN + r')\s*$', re.I)
PDF_GRID_PERIOD_COLUMN = re.compile(
    r'(?:year|month|quarter|date|(?:reference |reporting )?period|年|年份|月|月份|季度|日期|期间|时期)', re.I)


def table_unit_name(unit):
    unit = unicodedata.normalize('NFKC', unit).strip()
    return TABLE_UNIT_ALIASES.get(unit.casefold(), unit)


PERCENT_WITH_DENOMINATOR = re.compile(r'([%％]|percent)\s+(?:of|per)\s+\S.*', re.I)


def header_unit(source, offset, cell):
    if match := UNIT_IN_PARENS.search(cell) or UNIT_SUFFIX.search(cell):
        quote, offset = match[1], offset + match.start(1)
    else:
        quote, offset = cell.strip(), offset + len(cell) - len(cell.lstrip())
    # A percent with a denominator (% of GDP) keeps the exact percent sign as its anchor.
    if denominated := PERCENT_WITH_DENOMINATOR.fullmatch(quote):
        return '%', dict(chunk_id=source, quote=denominated[1], quote_start=offset)
    unit = table_unit_name(quote)
    if unit in TABLE_HEADER_UNITS:
        return unit, dict(chunk_id=source, quote=quote, quote_start=offset)
    return None


def pdf_grid_note(note, edge, *, before):
    """An explicit, adjacent unit declaration aligned with a detected PDF table."""
    if note['kind'] != 'text_block' or note['location'].split('/', 1)[0] != edge['location'].split('/', 1)[0]:
        return None
    box, grid = note.get('bbox'), edge.get('bbox')
    if box and grid:
        gap = grid[1] - box[3] if before else box[1] - grid[3]
        if not -2 <= gap <= 30 or min(box[2], grid[2]) <= max(box[0], grid[0]):
            return None
    raw_lines = note['text'].splitlines(keepends=True)
    line = (raw_lines[-1] if before else raw_lines[0]).rstrip('\r\n')
    offset = sum(map(len, raw_lines[:-1])) if before else 0
    match = re.fullmatch(r'\s*(?:units?|单位)\s*[:：]\s*(.+?)\s*', line, re.I)
    if match:
        return header_unit(note['chunk_id'], offset + match.start(1), match[1])
    if match := PDF_PERCENT_NOTE.fullmatch(line.strip()):
        return '%', dict(chunk_id=note['chunk_id'], quote=match[0], quote_start=offset + line.index(match[0]))
    return None


TEXT_ROW = re.compile(r'lines? (\d+)(?:-(\d+))?')


def pdf_segment(chunk):
    """A detected PDF grid is one table; its rows are never blank."""
    if chunk['kind'] == 'csv_row' and (match := PDF_GRID_ROW.fullmatch(chunk['location'])):
        return ('pdf', match[1]), None
    return None


def text_segment(chunk):
    """CSV/TSV rows of one file; consecutive physical lines form a table."""
    if chunk['kind'] in ('csv_row', 'tsv_row') and (match := TEXT_ROW.fullmatch(chunk['location'])):
        first = int(match[1])
        return ('text',), (first, int(match[2] or first))
    return None


XLSX_ROW = re.compile(r'(.+)!A\d+:[A-Z]+(\d+)')


def xlsx_segment(chunk):
    """Worksheet rows of one sheet; consecutive row numbers form a table."""
    if chunk['kind'] == 'csv_row' and (match := XLSX_ROW.fullmatch(chunk['location'])):
        row = int(match[2])
        return ('sheet', match[1]), (row, row)
    return None


def row_location(chunk):
    """Researcher-facing row position of a CSV/TSV/xlsx block, or '' (PDF pages and other kinds have their own)."""
    if chunk.get('kind') not in ('csv_row', 'tsv_row'):
        return ''
    location = chunk.get('location', '')
    if match := TEXT_ROW.fullmatch(location):
        return f'第 {match[1]} 行' if not match[2] else f'第 {match[1]}–{match[2]} 行'
    if match := XLSX_ROW.fullmatch(location):
        return f'工作表「{match[1]}」第 {match[2]} 行'
    return ''


TABLE_SEGMENTERS = (pdf_segment, text_segment)
# xlsx-local-3 prints cells as displayed; earlier parses printed stored values, whose units a header cannot vouch for.
XLSX_SEGMENTERS = (*TABLE_SEGMENTERS, xlsx_segment)


def is_number_cell(value):
    return bool(VALUE.fullmatch(value.strip()) or PAT.search(value))


class TableUnitIndex:
    """Index tables and their unit declarations once per document.

    A table is a run of consecutive non-blank rows of one container. A segmenter maps a block
    to (container, line span); blocks no segmenter recognizes are never indexed, so every
    other backend keeps its own behavior."""

    def __init__(self, chunks, *, xlsx=False):
        segmenters = XLSX_SEGMENTERS if xlsx else TABLE_SEGMENTERS
        self.rows = {}
        self.tables = {}
        self.notes = {}
        self.declarations = defaultdict(set)
        open_tables = {}
        chunks = list(chunks)
        positions = defaultdict(list)
        for position, chunk in enumerate(chunks):
            segment = next(filter(None, (segmenter(chunk) for segmenter in segmenters)), None)
            if segment is None:
                continue
            container, span = segment
            cid = chunk['chunk_id']
            cells = numeric_cells(chunk['text'], chunk['kind'])
            if not any(value.strip() for _, value in cells):
                open_tables.pop(container, None)
                continue
            current = open_tables.get(container)
            if current is None or span is not None and current[1] + 1 != span[0]:
                current = (container + (span[0] if span else 0,), 0)
                self.tables[current[0]] = dict(first=cid, headers=[], size=0)
            table = self.tables[current[0]]
            index = table['size']
            table['size'] += 1
            open_tables[container] = (current[0], span[1] if span else 0)
            self.rows[cid] = (current[0], index, [offset for offset, _ in cells], cells)
            positions[current[0]].append(position)
            if not any(is_number_cell(value) for _, value in cells):
                units = tuple(header_unit(cid, *cell) for cell in cells)
                if any(units):
                    table['headers'].append((index, units))
        note_tables = defaultdict(list)
        for key, rows in positions.items():
            if key[0] != 'pdf':
                continue
            for edge, neighbor, before in ((rows[0], rows[0]-1, True), (rows[-1], rows[-1]+1, False)):
                if 0 <= neighbor < len(chunks) and (note := pdf_grid_note(chunks[neighbor], chunks[edge], before=before)):
                    note_tables[neighbor].append((key, note))
                    self.declarations[note[1]['chunk_id']].add(key)
        for matches in note_tables.values():
            if len(matches) == 1:
                key, note = matches[0]
                if key not in self.notes:
                    self.notes[key] = note
                elif self.notes[key] and self.notes[key][0] != note[0]:
                    self.notes[key] = None

    def local_anchors(self, chunk, anchors, start=None):
        """Anchors that can speak for the value at start: not those pointing into another table,
        at another column of this table (its own row label excepted), nor at a unit declaration printed beside another table."""
        row = self.rows.get(chunk['chunk_id'])
        if row is None:
            return list(anchors)
        table, _, offsets, cells = row
        column = None if start is None else bisect_right(offsets, start) - 1
        kept = []
        for anchor in anchors:
            source = anchor.get('chunk_id') if isinstance(anchor, dict) else None
            if not isinstance(source, str):
                kept.append(anchor)
            elif source in self.rows:
                other = self.rows[source]
                if other[0] == table and (column is None or self.anchor_column(other, anchor) in (None, column)
                                          # The row's own label may complete a compound unit.
                                          or source == chunk['chunk_id'] and self.anchor_column(other, anchor) == 0):
                    kept.append(anchor)
            elif table in self.declarations.get(source, {table}):
                kept.append(anchor)
        return kept

    def anchor_column(self, row, anchor):
        """The column holding a quote that lies inside one cell of a row; None if it spans cells."""
        _, _, offsets, cells = row
        begin = anchor.get('quote_start')
        quote = anchor.get('quote')
        if type(begin) is not int or not isinstance(quote, str):
            return None
        column = bisect_right(offsets, begin) - 1
        if column < 0:
            return None
        pos, value = cells[column]
        return column if begin + len(quote) <= pos + len(value) else None

    def unit(self, chunk, start, end, anchors):
        cid = chunk['chunk_id']
        if cid not in self.rows:
            return None
        key, index, offsets, cells = self.rows[cid]
        column = bisect_right(offsets, start) - 1
        if column < 0:
            return None
        pos, value = cells[column]
        if end > pos + len(value) or not re.fullmatch(VALUE, value.strip()):
            return None
        table = self.tables[key]
        # The nearest header row above that declares a unit for this column wins.
        column_unit = next((units[column] for row, units in reversed(table['headers'])
                            if row < index and len(units) == len(cells) and units[column]), None)
        label_unit = None
        if column:
            offset, label = cells[0]
            if UNIT_IN_PARENS.search(label):
                label_unit = header_unit(cid, offset, label)
        if column_unit and label_unit:
            # Two printed units that disagree: leave the unit for review instead of choosing one.
            return column_unit if column_unit[0] == label_unit[0] else None
        if column_unit or label_unit:
            return column_unit or label_unit
        if (note := self.notes.get(key)) and table['first'] != cid:
            header_cells = self.rows[table['first']][3]
            if (len(header_cells) == len(cells)
                    and not PDF_GRID_PERIOD_COLUMN.fullmatch(header_cells[column][1].strip())):
                return note
        units = {}
        for anchor in anchors:
            if not isinstance(anchor, dict):
                continue
            source = anchor.get('chunk_id')
            if not isinstance(source, str) or source == cid or source not in self.rows:
                continue
            source_key, _, _, source_cells = self.rows[source]
            if source_key != key or len(source_cells) != len(cells):
                continue
            offset, cell = source_cells[column]
            quote = cell.strip()
            if (anchor.get('quote') != quote
                    or anchor.get('quote_start') != offset + len(cell) - len(cell.lstrip())):
                continue
            unit = table_unit_name(quote)
            if unit in TABLE_HEADER_UNITS or unit and column and re.fullmatch(r'单位|units?', source_cells[0][1].strip(), re.I):
                units.setdefault(unit, anchor)
        return next(iter(units.items())) if len(units) == 1 else None


def document_unit_index(doc, chunks=None):
    """The table unit index under the parse contract the document was read with."""
    return TableUnitIndex(doc['chunks'] if chunks is None else chunks,
                          xlsx=doc.get('parse_version') == PARSE_VERSIONS['xlsx-local'])


def visual_segments(text):
    """Split oversized charts on row boundaries without duplicating or altering source text."""
    start = size = count = 0
    for line in text.splitlines(keepends=True):
        numbers = sum(token not in FRACTIONS for _, _, token in
                      numeric_spans(dict(text=line, kind="visual_transcription")))
        if size and line.strip() and text[start:start+size].strip() and (
            size+len(line)>2500 or count+numbers>18
        ):
            yield start,text[start:start+size]
            start += size
            size = count = 0
        size += len(line)
        count += numbers
    if size:
        yield start,text[start:start+size]


def visual_column_unit(chunk, start, end, visible):
    """Find an exact, explicit unit in the same transcribed table column."""
    if chunk['kind'] != 'visual_transcription':
        return None
    text=chunk['text']
    offset=text.rfind('\n',0,start)+1
    row=text[offset:text.find('\n',end) if '\n' in text[end:] else len(text)]

    def columns(line):
        # The transcription may be a Markdown table or plain pipe-delimited rows.
        parts=list(re.finditer(r'[^|]*(?:\||$)',line.rstrip('\r\n')))
        cells=[(m.start(),m.group().removesuffix('|')) for m in parts if m.group()]
        if line.lstrip().startswith('|'):
            cells=cells[1:]
        return cells

    row_cells=columns(row)
    column=next((i for i,(pos,cell) in enumerate(row_cells)
                 if pos<=start-offset and end-offset<=pos+len(cell)),None)
    if column is None or len(row_cells)<2:
        return None
    location=visual_location(chunk['location'])
    target_segment=re.search(r'/chars (\d+)-\d+$',chunk['location'])
    matches=[]
    for source in visible.values():
        if source['kind']!='visual_transcription' or visual_location(source['location'])!=location:
            continue
        source_segment=re.search(r'/chars (\d+)-\d+$',source['location'])
        if source['chunk_id']!=chunk['chunk_id']:
            if not source_segment or not target_segment or int(source_segment[1])>=int(target_segment[1]):
                continue
        lines=source['text'].splitlines(keepends=True)
        line_offset=0
        for index,line in enumerate(lines):
            header=columns(line)
            divider=columns(lines[index+1]) if index+1<len(lines) else []
            markdown=(line.lstrip().startswith('|') and len(divider)==len(header)
                      and all(re.fullmatch(r':?-{3,}:?',cell.strip()) for _,cell in divider))
            # A plain table's first row is eligible only at the original image start.
            plain=(index==0 and not line.lstrip().startswith('|')
                   and (source_segment is None or int(source_segment[1])==1))
            if ((markdown or plain) and len(header)==len(row_cells)
                    and (source['chunk_id']!=chunk['chunk_id'] or line_offset<offset)):
                pos,cell=header[column]
                match=re.search(r'[（(]([^（）()]+)[）)]\s*$',cell)
                if match and match[1] in UNITS:
                    unit=match[1]
                    matches.append((unit,dict(chunk_id=source['chunk_id'],quote=unit,
                                               quote_start=line_offset+pos+match.start(1))))
                else:
                    matches.append(None)
            line_offset+=len(line)
    return matches[0] if len(matches)==1 else None


def number_candidates(chunks,evidence,*,spans=None):
    """Enumerate unit-bearing numbers and exact bare cell spans."""
    by=defaultdict(list)
    for e in evidence:
        if e.get('value') is not None and type(e.get('value_start')) is int and nonempty(e.get('value_literal')):
            start=e['value_start']
            by[e['chunk_id']].append((start,start+len(e['value_literal']),e['id']))
    rows=[]
    for c in chunks:
        cid=c['chunk_id']
        for a,b,token in (numeric_spans(c) if spans is None else spans[cid]):
            mapped=[eid for start,end,eid in by[cid] if start<=a and b<=end]
            rows.append(dict(chunk_id=cid,start=a,end=b,token=token,evidence_ids=mapped))
    return rows

def numeric_cell_bounds(text,kind,start,end,*,cells=None):
    return next(((offset,offset+len(value)) for offset,value in (numeric_cells(text,kind) if cells is None else cells)
                 if offset<=start and end<=offset+len(value)),None)


UNIT_CONTEXT_ERROR = 'unit not supported by literal/quoted unit context'


def check_numeric(e,text,a,b,bad,kind=None,*,cells=None,table_unit=None,local_anchors=None):
    literal=e['value_literal']
    value=e['value']
    unit=e['unit']
    start=e['value_start']
    if not isinstance(value,str) or not isinstance(unit,str):
        bad('numeric value/unit must be strings')
        return
    cell=numeric_cell_bounds(text,kind,start,start+len(literal),cells=cells)
    if cell is None:
        bad('numeric literal crosses cell boundary'); return
    lo,hi=cell
    # Keep lexical checks and local qualifiers within the same cell.
    # No numeric conversions, except documented common exact Chinese fractions and explicit direction.
    if literal in FRACTIONS:
        match = FRACTION_PATTERN.match(text, start)
        if not match or match.group() != literal:
            bad('partial numeric token')
        if value!=FRACTIONS[literal] or unit!='比例': bad('fraction mismatch')
        check_qualifier(e,text,bad,lo,hi)
        return
    normalized=lambda x:unicodedata.normalize('NFKC',x).replace('−','-')
    lit=normalized(literal)
    val=normalized(value)
    match=re.search(VALUE,lit)
    if not match or not VALUE.fullmatch(val):
        bad('unsupported or nonnumeric value; retain as qualitative claim for review')
        return
    raw,suffix=printed_value(lit)
    percent_range=PERCENT_RANGE.fullmatch(lit)
    # Require the full source number, not a suffix or a truncated grouped value.
    number_start=start+match.start()
    number_end=start+(percent_range.end(2) if percent_range else match.end())
    before=text[max(lo,number_start-1):number_start]
    after_number=text[number_end:min(hi,number_end+2)]
    if re.search(r'\d(?:\s*[%％])?\s*[-—–]\s*$',text[lo:number_start]) or re.match(r'\s*[-—–]\s*[+−-]?\d',text[start+len(literal):hi]): bad('partial numeric range')
    if (before and (before.isdigit() or before in '.．+-−' or before in ',，' and number_start>=lo+2 and text[number_start-2].isdigit())) or re.match(r'[,，.．]\d|\d',after_number): bad('partial numeric token')
    # Reject unrelated additional digits and unsupported range syntaxes instead of guessing.
    if not percent_range and re.search(r'\d',lit[:match.start()]+suffix): bad('ambiguous numeric literal')
    vals=lambda x:[Decimal(normalize_number(z)) for z in NUMBER_PARTS.fullmatch(x).groups() if z is not None]
    expected=vals(raw)
    actual=vals(val)
    if expected!=actual:
        # Negative semantic direction must be locally supported; no arbitrary sign inversion.
        left=text[max(a,lo,start-14):start]
        right=text[start+len(literal):min(b,hi,start+len(literal)+10)]
        negative=not raw.startswith(('-', '+')) and len(expected)==1 and actual==[-expected[0]] and (re.search(r'(下降|下跌|减少|收缩|降低|负增长)(约|近|了|逾|超过)?\s*(?:\d+(?:\.\d+)?\s*[%％]\s*[和及、与]\s*)?$',left) or re.match(r'(的)?财政赤字',right))
        if not negative: bad('numeric magnitude/sign mismatch')
    literal_unit=re.sub(r'(?:以上|以下|左右|或更多|或更少)$','',suffix).strip()
    base='基点' if literal_unit=='个基点' else literal_unit if literal_unit in UNITS else None
    context=text[max(a,lo):min(b,hi)]
    # A quoted row/header anchor can establish a compound unit, not a numeric token.
    # local_anchors lets a table's index drop anchors that point into another table.
    anchors=[x['quote'] for x in (e.get('relation_anchors',[]) if local_anchors is None else local_anchors) if isinstance(x,dict) and isinstance(x.get('quote'),str)]
    row = _display_cells(e.get('quote', '')) if kind in ('table_row', 'visual_transcription') else None
    # The row label supplies a measurement applying to every data column.
    unit_context=' '.join([context, row[0] if row else '', *anchors])
    # Compound rate unit may be explicit in the same quote or row header.
    permitted={base} if base else set()
    # Exact nonstandard units are allowed only when the full suffix literally matches.
    if literal_unit and literal_unit==normalized(unit): permitted.add(unit)
    counted=unit[len(literal_unit):] if isinstance(unit,str) and unit.startswith(literal_unit) else ''
    if literal_unit in MAGNITUDES and COUNT_WORD.fullmatch(counted) and text[start+len(literal):hi].startswith(counted):
        permitted.add(unit)
    if base=='个百分点': permitted.add('百分点')
    if base in ('万桶','桶') and re.search(r'日产[量能]|每日|每桶/日|桶/日|bpd',unit_context,re.I): permitted.add(base+'/日')
    if base in ('美元','迪拉姆'):
        if '每桶' in unit_context: permitted.add(base+'/桶')
        if '每升' in unit_context: permitted.add(base+'/升')
    # A table's printed unit must belong to this table, even if a model quotes another unit note.
    # Legacy cached atoms may report 'unknown' for a declared table; the unknown_unit rule below keeps them valid.
    if not literal_unit and table_unit and unit != 'unknown':
        permitted = {unit} if table_unit_name(unit) == table_unit else {table_unit}
    if not base and table_unit is None and (kind != 'text_block' or unit not in ('%', '％')) and any(x.strip()==unit for x in anchors):
        permitted.add(unit)
    if not base and not table_unit and not any(literal_unit.startswith(u) for u in UNITS):
        # Small explicit bilingual lexicon for units/counted entities in the same quoted clause or table row.
        # Semantic association of a count to its entity still belongs to the reviewer.
        english={'家':r'\b(?:firms|businesses|companies|enterprises)\b','份':r'\bapplications\b','次':r'\b(?:resubmissions|times)\b','个百分点':r'\bpercentage points?\b','%':r'\bpercent\b','美元':r'\bUSD\b','天':r'\bdays?\b'}
        for u,pattern in english.items():
            if re.search(pattern,context,re.I): permitted.add(u)
    unknown_unit = unit == 'unknown' and not literal_unit and not permitted
    if unit not in permitted and not unknown_unit:
        bad(UNIT_CONTEXT_ERROR)
        if literal_unit: bad(f'printed unit in source is "{literal_unit}"; unit must repeat it verbatim')
    attached=PAT.match(text[lo:hi],number_start-lo)
    if attached and lo+attached.end()>start+len(literal):
        bad('partial numeric token or missing attached unit')
    after=text[start+len(literal):min(hi,start+len(literal)+32)]
    # A numeric literal must not stop before another digit, a range endpoint, or an attached Chinese unit.
    if re.search(r'\d$',lit) and (re.match(r'[.,]\d|[—–-]\d|[eE][+-]?\d',after) or any(after.startswith(u) for u in UNITS)):
        bad('partial numeric token or missing attached unit')
    if literal_unit and any(after.startswith(u) for u in ('万','亿','/','美元','迪拉姆','元','桶','吨')): bad('partial unit expression')
    check_qualifier(e,text,bad,lo,hi)

QUALIFIERS = {
    'gt': r'超过|逾|\b(?:over|more than)\b', 'ge': r'以上|至少|\bat least\b',
    'lt': r'不足|低于|\bless than\b', 'le': r'以下|至多|\bat most\b',
    'approx': r'大约|约|近|左右|\b(?:approximately|about)\b',
}

def qualifier_kinds(text):
    return {k for k,p in QUALIFIERS.items() if re.search(p,text,re.I)}

def source_numeric_qualifier(e,text,lo,hi):
    pos=e['value_start']
    literal=e['value_literal']
    end=pos+len(literal)
    left=text[max(lo,pos-60):pos]
    right=text[end:min(hi,end+16)]
    prefix=r'(?:大约|超过|不足|低于|至少|至多|约|近|逾|\b(?:more than|less than|approximately|about|at least|at most|over)\b)'
    before=re.search(prefix+r'\s*(?:为|每桶|每升|每吨|每人|每年|每日|每月|为每桶|为每升)?\s*$',left,re.I)
    after=re.match(r'\s*(?:以上|以下|左右)',right)
    near=(before.group() if before else '')+literal+(after.group() if after else '')
    matches=[m for pattern in QUALIFIERS.values() for m in re.finditer(pattern,near,re.I)]
    if matches:
        return ' '.join(m.group() for m in sorted(matches,key=lambda match: match.start()))
    # A single approximation can govern a coordinated list (约7%和26%).
    coordinated=re.search(prefix+r'\s*'+NUMBER+r'\s*(?:%|％|个百分点)\s*(?:和|及|、|与)\s*$',left,re.I)
    if coordinated:
        approx=re.search(QUALIFIERS['approx'],coordinated.group(),re.I)
        if approx:
            return approx.group()
    return None


def check_qualifier(e,text,bad,lo,hi):
    required=qualifier_kinds(source_numeric_qualifier(e,text,lo,hi) or '')
    actual=qualifier_kinds(str(e.get('qualifier') or ''))
    if actual!=required or (e.get('qualifier') is not None and not actual):
        bad('numeric qualifier missing, inconsistent or unsupported by source')


def review_record_hash(row,evidence):
    """Bind the actual accepted block judgment to its complete evidence."""
    return key([dict((k,v) for k,v in row.items() if k!='review_receipt'),
                sorted(({k:v for k,v in e.items() if k not in IDENTITY_FIELDS} for e in evidence),key=lambda e:e['id'])])


def anchored_text(atom, value, extra=()):
    """Every listed part of value occurs in the main quote, a relation anchor or extra source text."""
    if not nonempty(value):
        return False
    quotes = [atom.get('quote'), *(a.get('quote') for a in atom.get('relation_anchors', []) if isinstance(a,dict)), *extra]
    return all(any(isinstance(quote,str) and part in quote for quote in quotes)
               for part in (x.strip() for x in str(value).split('、')) if part) and bool(str(value).strip('、 '))


PUBLICATION_DATE = re.compile(r"(?P<year>[0-9]{4})(?:年(?:(?P<month>[0-9]{1,2})月(?:(?P<day>[0-9]{1,2})日)?)?|-(?P<iso_month>[0-9]{2})(?:-(?P<iso_day>[0-9]{2}))?)?")
REPORT_DATE = re.compile(r"[0-9]{4}年[0-9]{1,2}月(?:[0-9]{1,2}日)?")
GENERIC_INSTITUTIONS = {"报告", "该报告", "本报告", "机构", "report", "the report", "unknown"}


def valid_publication_date(value):
    match = PUBLICATION_DATE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return False
    try:
        date(int(match["year"]), int(match["month"] or match["iso_month"] or 1),
             int(match["day"] or match["iso_day"] or 1))
    except ValueError:
        return False
    return True


NON_ISSUER_LABEL = re.compile(r"(?:sources?|notes?|fig(?:ure)?|tables?|charts?|exhibit)\b.*", re.I)
REPORT_TITLE_START = re.compile(r"《|[0-9]{4}年[0-9]{1,2}月")


def heading_provenance(chunk):
    """Recognize explicit issuer labels and issuer–report headings in a block.
    A Latin label is an issuer in a heading block. In a paragraph it may equally
    name an indicator (PMI：…, CPI：…), so it counts only when a report title follows."""
    text = chunk['text'].strip()
    rating = re.fullmatch(r"([^：:，,。]{1,24}?)维持.*信用评级.*[：:]", text)
    if rating:
        return rating[1], None
    label, separator, title = text.partition("：" if "：" in text else ":")
    if not separator:
        return None, None
    if "报告" in label and (match := re.fullmatch(r"(.+?)(?:[-–—]|(?=[0-9]{4}年))(.+)", label)):
        label, title = match.groups()
    elif not title and "-" in label:
        label, title = label.split("-", 1)
    label, title = label.strip(), title.strip()
    if label == "惠誉评级":
        label = "惠誉"
    latin = (re.fullmatch(r"[A-Za-z][A-Za-z0-9 .&'-]{0,48}", label) and not NON_ISSUER_LABEL.fullmatch(label)
             and (chunk['kind'] == 'heading' or REPORT_TITLE_START.match(title)))
    explicit = latin or re.search(r"银行$|研究院$|管理局$|旅游部$|^惠誉$", label)
    return (label, title or None) if explicit and label.casefold() not in GENERIC_INSTITUTIONS else (None, None)


def numeric_direction(atom):
    literal = atom.get("value_literal")
    if isinstance(literal, str):
        number, _ = printed_value(literal)
        if number and normalize_number(number).startswith("-"):
            return "down"
        if number and normalize_number(number).startswith("+"):
            return "up"
    meaning = numeric_meaning(atom)
    return meaning[0] if meaning else None


def printed_date(value):
    """Source wording of a normalized YYYY-MM[-DD] date (2026-10 -> 2026年10月); other values unchanged."""
    match = re.fullmatch(r'(\d{4})-(\d{2})(?:-(\d{2}))?', str(value))
    if not match:
        return value
    return f'{match[1]}年{int(match[2])}月' + (f'{int(match[3])}日' if match[3] else '')


def anchored_source_field(atom, field, *, strict_source_fields=True):
    value = atom.get(field)
    if strict_source_fields and field == 'publication_date' and not valid_publication_date(value):
        return False
    if (strict_source_fields and field == 'original_institution' and isinstance(value, str)
            and value.strip().casefold() in GENERIC_INSTITUTIONS):
        return False
    extra = web_source_text(atom)
    return anchored_text(atom, value, extra) or (field == 'publication_date' and anchored_text(atom, printed_date(value), extra))


def anchored_event_time(atom):
    return anchored_text(atom, atom.get('event_time'))


# Source attribution fields must be printed in the cited source text, never inferred.
SOURCE_TEXT_FIELDS = ('original_institution', 'publication_date')


def web_source_text(atom):
    web = atom.get('web_source')
    return [web[k] for k in ('title', 'publisher', 'publication_date') if isinstance(web, dict) and isinstance(web.get(k), str)]


def is_section_heading(chunk):
    """A structural heading, or a paragraph that names a report issuer (IMF：《…》)."""
    return chunk['kind'] == 'heading' or (chunk['kind'] == 'paragraph' and bool(heading_provenance(chunk)[0]))


def section_heading(chunks, chunk_id):
    """Nearest preceding heading of a block in document reading order."""
    heading = None
    for chunk in chunks:
        if is_section_heading(chunk):
            heading = chunk
        if chunk['chunk_id'] == chunk_id:
            return heading
    return None


TABLE_LINE = re.compile(r'[ \t]*\|[^\n]*\|[ \t]*')
DIVIDER_CELL = re.compile(r'\s*:?-{3,}:?\s*')


def _row_cells(line):
    return line.strip().strip('|').split('|')


def _pipe_rows(text):
    """(start, exact stripped row, is_divider) for each pipe-delimited line."""
    rows = []
    offset = 0
    for line in text.splitlines(keepends=True):
        body = line.rstrip('\r\n')
        if TABLE_LINE.fullmatch(body):
            lead = len(body) - len(body.lstrip())
            rows.append((offset + lead, body.strip(), all(DIVIDER_CELL.fullmatch(c) for c in _row_cells(body))))
        offset += len(line)
    return rows


def table_header(chunk, quote_start, chunks):
    """Exact header row anchor for a quoted table data row, or None.

    DOCX table rows use row 1 of the same table. Transcribed tables use the
    nearest preceding Markdown header (a row followed by a divider) of the same
    image with the same number of columns.
    """
    if type(quote_start) is not int:
        return None
    if chunk['kind'] == 'table_row':
        match = re.fullmatch(r'(.+)/row (\d+)', chunk['location'])
        if not match or match[2] == '1':
            return None
        header = next((c for c in chunks if c['kind'] == 'table_row' and c['location'] == match[1] + '/row 1'), None)
        return None if header is None else dict(chunk_id=header['chunk_id'], quote=header['text'], quote_start=0)
    if chunk['kind'] != 'visual_transcription':
        return None
    rows = _pipe_rows(chunk['text'])
    row = next((r for r in rows if r[0] <= quote_start < r[0] + len(r[1])), None)
    if row is None or row[2]:
        return None
    width = len(_row_cells(row[1]))
    image = visual_location(chunk['location'])
    segment = lambda c: int(m[1]) if (m := re.search(r'/chars (\d+)-\d+$', c['location'])) else 1
    # Rows of every segment of the same image in reading order: (chunk_id, start, row, is_divider).
    lines = [(source['chunk_id'], *line) for source in sorted(
        (c for c in chunks if c['kind'] == 'visual_transcription' and visual_location(c['location']) == image),
        key=segment) for line in _pipe_rows(source['text'])]
    current = lines.index((chunk['chunk_id'], *row))
    is_header = lambda i: not lines[i][3] and i + 1 < len(lines) and lines[i + 1][3]
    if is_header(current):
        return None
    for i in range(current - 1, -1, -1):
        if is_header(i) and len(_row_cells(lines[i][2])) == width:
            return dict(chunk_id=lines[i][0], quote=lines[i][2], quote_start=lines[i][1])
    return None


def table_value_cell(chunk, start, chunks):
    """Whether offset start lies in a data cell (not the row-label column) of a
    table row whose exact header is known; such a number is a reported value."""
    if table_header(chunk, start, chunks) is None:
        return False
    if chunk['kind'] == 'table_row':
        return ' | ' in chunk['text'][:start]
    row = next(r for r in _pipe_rows(chunk['text']) if r[0] <= start < r[0] + len(r[1]))
    return chunk['text'][row[0]:start].count('|') > 1


def duplicate_summaries(evidence):
    """IDs of records sharing their block and exact summary with another record (a review prompt, not a gate)."""
    groups = defaultdict(list)
    for e in evidence:
        groups[e.get('chunk_id'), e.get('summary')].append(e.get('id'))
    return {eid for ids in groups.values() if len(ids) > 1 for eid in ids}


def forecast_row(label, row, chunk, chunks):
    """A year-end oil-output row shares its forecast basis across country columns."""
    match = re.fullmatch(r'(\d{4})年底(?:石油|原油)日产量', label)
    if not match or chunk['kind'] != 'visual_transcription':
        return None
    year = match[1]
    values = re.findall(r'\d+(?:\.\d+)?万桶', row)
    if not values:
        return None
    stated = re.compile(r'预计(?:' + year + r'年)?年底(?:将)?达到('
                        + '|'.join(map(re.escape, values)) + ')')
    section = section_heading(chunks, chunk['chunk_id'])
    if section is None:
        return None
    in_section = False
    for candidate in chunks:
        if candidate == section:
            in_section = True
            continue
        if not in_section:
            continue
        if candidate['kind'] == 'heading' or heading_provenance(candidate)[0]:
            break
        text = candidate['text']
        if candidate['kind'] == 'paragraph' and year + '年' in text and '日产量' in text:
            if stated.search(text):
                return dict(chunk_id=candidate['chunk_id'], quote=text, quote_start=0)
    return None


REGIONAL_NAMES = re.compile(r'阿联酋|沙特(?:阿拉伯)?|阿曼|卡塔尔|巴林|科威特|海合会|迪拜|阿布扎比')
NAMED_INDICATORS = re.compile(
    r'实际增加值|实际GDP|名义GDP|非石油GDP|石油GDP|CPI通胀率|通胀率|'
    r'财政(?:盈余|赤字|收入|支出)|经常账户盈余|(?:公共|合并)?债务率|'
    r'非石油(?:贸易额|出口额|经济)|(?:原油|石油)?日产量|非石油PMI|基准利率')


def pdf_row_label(line):
    """Printed row label of a PDF grid row (a label followed by numeric columns), or None."""
    if not pdf_row_cells(line):
        return None
    label = re.match(r'\s*(\D+?)(?=[ \t]+[+\-−]?\d)', line)[1].strip()
    return label if label and len(label) <= 80 and re.search(r'[^\W\d_]', label) else None


def printed_indicator(quote, summary):
    """Only copy a uniquely named metric that appears in both source and claim."""
    names = {m for m in NAMED_INDICATORS.findall(summary) if m in quote}
    return next(iter(names)) if len(names) == 1 else None


def chart_geography(chunk, chunks):
    """Identify the subject of a single-country macro table from its preceding text."""
    loc = visual_location(chunk['location'])
    if not any(c['kind'] == 'visual_transcription' and visual_location(c['location']) == loc
               and '宏观经济历史数据及预测' in c['text'] for c in chunks):
        return None
    previous = None
    for c in chunks:
        if c['kind'] == 'visual_transcription' and visual_location(c['location']) == loc:
            break
        if c['kind'] == 'heading':
            previous = None
        elif c['kind'] == 'paragraph':
            previous = c
    if previous:
        names = set(REGIONAL_NAMES.findall(previous['text']))
        if len(names) == 1:
            return next(iter(names)), previous
    return None


def numeric_reference_period(atom):
    """Extract a uniquely scoped period from a dated event or a fiscal contrast."""
    quote = atom.get('quote') or ''
    start, offset = atom.get('value_start'), atom.get('quote_start')
    if type(start) is not int or type(offset) is not int or not 0 <= start-offset < len(quote):
        return None
    boundary = re.compile(r'[。；;！？!?\n]|(?<!\d)\.(?!\d)')
    position = start - offset
    left = max((m.end() for m in boundary.finditer(quote, 0, position)), default=0)
    right = boundary.search(quote, position)
    sentence = quote[left:right.start() if right else len(quote)]
    if match := re.search(r'(\d{1,2})月(\d{1,2})日[^，,]*[，,]([^，,]+)在(\d{1,2})日', sentence):
        if match[2] == match[4]:
            return match[1] + '月' + match[2] + '日'
    if match := re.match(r'尽管(\d{4}年)财政支出.+，政府合并', sentence.strip()):
        comparator = sentence.find('，远低于')
        if comparator >= 0 and position-left < comparator:
            return match[1]
    return None


CITING_SUFFIX = re.compile(r'\s*(?:认为|称|表示|指出|材料|报告)')


def citing_institution(value, issuer, cited):
    """The citing report of a quoted institution is the issuer its section heading
    names, distinct from the cited original_institution. A name followed only by a
    reporting verb or 材料/报告 is that issuer; any other value is not a citing report."""
    if not isinstance(value, str) or not issuer:
        return None
    value = value.strip()
    if value.startswith(issuer) and CITING_SUFFIX.fullmatch(value[len(issuer):]):
        value = issuer
    return value if value == issuer and value != cited else None


def host_context(e, chunk, chunks, *, unit_index=None):
    """Deterministic host-owned fields shared by every submission path: the
    exact table header anchor, the section heading anchor for provenance printed
    only there, and numeric bounds. chunks are in reading order. Returns a new record."""
    e = dict(e)
    header = table_header(chunk, e.get('quote_start'), chunks)
    anchors = list(e.get('relation_anchors', []))
    if header is not None and header not in anchors:
        anchors.append(header)
    e['relation_anchors'] = anchors
    start, literal = e.get('value_start'), e.get('value_literal')
    if e.get('value') is not None and type(start) is int and nonempty(literal) and not printed_value(literal)[1]:
        explicit = source_table_unit(chunk, start, start+len(literal), chunks, anchors=anchors,
                                     unit_index=unit_index)
        reported = e.get('unit')
        if explicit:
            canonical_unit, unit_anchor = explicit
            # A conflicting reported unit keeps its value but still carries the table's printed unit for review.
            if reported in (None, 'unknown') or isinstance(reported, str) and table_unit_name(reported) == canonical_unit:
                if reported in (None, 'unknown') or reported == '％':
                    e['unit'] = canonical_unit
            if unit_anchor not in anchors:
                anchors.append(unit_anchor)
    heading = section_heading(chunks, chunk['chunk_id'])
    if heading:
        institution, title = heading_provenance(heading)
        anchor = dict(chunk_id=heading['chunk_id'], quote=heading['text'], quote_start=0)
        preceding = {c['chunk_id'] for c in chunks if c['chunk_id'] != heading['chunk_id']
                     and c['kind'] == 'heading'}
        current = e.get('original_institution')
        # An earlier section heading cannot establish the issuer of this section.
        local = dict(e, relation_anchors=[a for a in anchors if a['chunk_id'] not in preceding])
        if institution and (not nonempty(current)
                            or current.strip().casefold() in GENERIC_INSTITUTIONS
                            or anchored_text(e, current) and not anchored_text(local, current)):
            e['original_institution'] = institution
        current = e.get('original_institution')
        # A date printed only in an earlier section heading dates another report.
        if (e.get('publication_date') is not None and anchored_source_field(e, 'publication_date')
                and not anchored_source_field(local, 'publication_date')):
            e['publication_date'] = None
        if institution and current == institution:
            if title:
                e['report_title'] = title
            dates = REPORT_DATE.findall(title or '')
            if len(dates) == 1 and valid_publication_date(dates[0]):
                e['publication_date'] = dates[0]
        elif (institution and nonempty(current)
              and re.search(r'报告(?:引用|援引|转引)' + re.escape(current), e.get('quote') or '')):
            e['attribution'] = institution
            if anchor not in anchors:
                anchors.append(anchor)
        for k in (*SOURCE_TEXT_FIELDS, 'report_title'):
            if nonempty(e.get(k)) and anchored_text(dict(e, quote=heading['text'], relation_anchors=[]), e[k]):
                if anchor not in anchors:
                    anchors.append(anchor)
    if chunk['kind'] == 'visual_transcription':
        caption = re.search(r'(?:数据来源|图表来源|资料来源)[：:]\s*([^。；;\n]+)', chunk['text'])
        if caption:
            issuer = caption[1].strip()
            # Only a single named source is an issuer; 「Wind，作者整理」 lists compilers.
            if (issuer.casefold() not in GENERIC_INSTITUTIONS
                    and not re.search(r'[，,、；;/]|整理|公开资料|公告', issuer)):
                e['original_institution'] = issuer
                anchor = dict(chunk_id=chunk['chunk_id'], quote=caption[0], quote_start=caption.start())
                if anchor not in anchors:
                    anchors.append(anchor)
                if heading and issuer != institution:
                    e.pop('report_title', None)
                    e['publication_date'] = None
    if e.get('publication_date') is not None and not valid_publication_date(e['publication_date']):
        e['publication_date'] = None
    if (current := e.get('original_institution')) and isinstance(current, str) and current.strip().casefold() in GENERIC_INSTITUTIONS:
        e['original_institution'] = None
    if 'attribution' in e:
        issuer = heading_provenance(heading)[0] if heading else None
        citing = citing_institution(e['attribution'], issuer, e.get('original_institution'))
        if citing is None:
            e.pop('attribution')
        else:
            e['attribution'] = citing
            anchor = dict(chunk_id=heading['chunk_id'], quote=heading['text'], quote_start=0)
            if anchor not in anchors:
                anchors.append(anchor)
    if e.get('value') is not None:
        if direction := numeric_direction(e):
            e['value_direction'] = direction
        if e.get('reference_period') in (None, 'unknown'):
            if period := numeric_reference_period(e):
                e['reference_period'] = period
        if header:
            table_row = e['quote']
            row_label = table_row.strip().strip('|').split('|')[0].strip()
            column = header_cell(header, table_row, e['value_start'] - e['quote_start'])
            if column and e.get('indicator') in (None, 'unknown'):
                if header['quote'].strip().strip('|').split('|')[0].strip() == '指标':
                    e['indicator'] = row_label
                elif not re.fullmatch(r'\d{4}年?[A-Za-z]?', column):
                    e['indicator'] = column
            if column and e.get('reference_period') in (None, 'unknown') and re.fullmatch(r'\d{4}年?[A-Za-z]?', column):
                e['reference_period'] = column
            if e.get('unit') == '万桶' and re.search(r'日产[量能]', row_label):
                e['unit'] = '万桶/日'
            marked_period = re.fullmatch(r'\d{4}年?([ef])', column or '', re.I)
            if marked_period and e.get('information_type') in ('事实数据', '预测/估计数据'):
                subtype = '估计数据' if marked_period[1].lower() == 'e' else '预测数据'
                e.update(reference_period=column, information_type='预测/估计数据',
                         information_subtype=subtype, classification_reason=f'图表表头 {column} 标为{subtype}')
            elif e.get('information_type') == '事实数据':
                forecast = forecast_row(row_label, table_row, chunk, chunks)
                if '预测' in row_label or forecast:
                    e.update(information_type='预测/估计数据', information_subtype='预测数据',
                             classification_reason='图表行标签或同节正文明确为预测')
                    if forecast and forecast not in anchors:
                        anchors.append(forecast)
        if e.get('geography') in (None, 'unknown') and chunk['kind'] == 'visual_transcription':
            if context := chart_geography(chunk, chunks):
                geography, paragraph = context
                e['geography'] = geography
                offset = paragraph['text'].index(geography)
                anchor = dict(chunk_id=paragraph['chunk_id'], quote=geography, quote_start=offset)
                if anchor not in anchors:
                    anchors.append(anchor)
        if e.get('indicator') in (None, 'unknown'):
            if indicator := printed_indicator(e.get('quote') or '', e.get('summary') or ''):
                e['indicator'] = indicator
            elif chunk['kind'] == 'text_block' and (label := pdf_row_label(e.get('quote') or '')):
                e['indicator'] = label
    elif e.get('information_type') == '预测/估计数据' and re.search(
            r'判断.{0,35}(?:悲观|谨慎)|较.{0,30}(?:悲观|谨慎)|更为?(?:悲观|谨慎)', e.get('quote') or ''):
        e.update(information_type='观点判断', information_subtype='评价判断',
                 classification_reason='原文比较预测判断的倾向')
    e.pop('value_min', None)
    e.pop('value_max', None)
    if e.get('value') is not None:
        try:
            e.update(value_bounds(e['value']))
        except ValueError:
            pass  # check_numeric reports the unsupported value itself.
    return e


def _display_cells(text):
    """Cells of a Markdown table row or a DOCX ' | '-joined table row, else None."""
    if TABLE_LINE.fullmatch(text):
        return [c.strip() for c in _row_cells(text)]
    return [c.strip() for c in text.split(' | ')] if ' | ' in text else None


def display_quote(e):
    """Reader-facing quote: a table row becomes 列名：值 pairs from its single header anchor."""
    quote = e['quote']
    cells = _display_cells(quote)
    if cells is None:
        return quote
    # Label columns only from a single candidate header anchor; never guess between several.
    headers = [labels for a in e.get('relation_anchors', []) if a['quote'] != quote
               for labels in [_display_cells(a['quote'])] if labels and len(labels) == len(cells)]
    if len(headers) != 1:
        return '；'.join(cells)
    header, = headers
    return '；'.join(f'{h}：{c}' if h else c for h, c in zip(header, cells))


def header_cell(header, row, column_offset):
    """Header text of the column containing column_offset within an exact row string."""
    cells = _row_cells(row)
    lead = len(row) - len(row.lstrip().lstrip('|'))
    position = lead
    for index, cell in enumerate(cells):
        if position <= column_offset < position + len(cell):
            labels = _row_cells(header['quote'])
            return labels[index].strip() if index < len(labels) else None
        position += len(cell) + 1
    return None


def value_bounds(value):
    """Numeric lower/upper bounds of a validated printed value, range or supported fraction."""
    text = normalize_number(str(value))
    fraction = re.fullmatch(r'(\d+)/(\d+)', text)
    if fraction:
        if int(fraction[2]) == 0:
            raise ValueError('fraction with zero denominator')
        number = float(Decimal(fraction[1]) / Decimal(fraction[2]))
        return dict(value_min=number, value_max=number)
    parts = NUMBER_PARTS.fullmatch(text)
    if not parts:
        raise ValueError('unsupported numeric value')
    low, high = (float(Decimal(normalize_number(x))) for x in (parts[1], parts[2] or parts[1]))
    return dict(value_min=min(low, high), value_max=max(low, high))


def retained_field_issues(e):
    """Field constraints that remain verifiable without a retained source file."""
    problems = []
    bad = problems.append
    allowed = EVIDENCE_FIELDS | {'subjects', 'attribution'} | IDENTITY_FIELDS
    if set(e)-allowed: bad('unknown evidence fields: '+str(sorted(set(e)-allowed)))
    for k in ('summary','geography','indicator','report_label'):
        if not nonempty(e.get(k)): bad('missing '+k)
    for k in ('original_institution','publication_date','reference_period','value','unit','basis','qualifier'):
        if k not in e: bad('missing field '+k)
    for k in ('original_institution','publication_date','reference_period','basis','qualifier','unit','value'):
        if e.get(k) is not None and not nonempty(e[k]): bad('invalid field type/value '+k)
    if e.get('value') is None and e.get('unit') is not None: bad('unit without numeric value')
    if e.get('value') is not None and (not nonempty(e.get('value')) or not nonempty(e.get('unit')) or not nonempty(e.get('reference_period'))): bad('missing quantitative value/unit/period')
    if e.get('status')!='unverified': bad('retrieval cannot certify factual truth')
    labels = e.get('subjects')
    if not isinstance(labels,list) or not labels or not all(nonempty(t) for t in labels) or len(set(labels))!=len(labels): bad('missing subject labels')
    problems.extend(check_classification(e))
    return problems


def source_table_unit(chunk, start, end, chunks, *, anchors=(), unit_index=None):
    if anchor := pdf_table_unit(chunk, start, end, chunks):
        return '%', anchor
    if chunk['kind'] not in ('csv_row', 'tsv_row'):
        return None
    if unit_index is None:
        unit_index = TableUnitIndex(chunks)
    return unit_index.unit(chunk, start, end, anchors)


def forecast_candidate_issue(atom):
    """Offer the reviewer a literal clue, without deciding its meaning."""
    quote, literal = atom.get('quote'), atom.get('value_literal')
    start, quote_start = atom.get('value_start'), atom.get('quote_start')
    if not isinstance(quote, str) or not nonempty(literal):
        return None
    if type(start) is int and type(quote_start) is int:
        offset = start - quote_start
        if offset < 0 or not quote.startswith(literal, offset):
            return None
    elif quote.count(literal) == 1:
        offset = quote.index(literal)
    else:
        return None
    prefix = re.split(r'[，,。.!！?？；;：:\n]', quote[:offset])[-1].lower()
    summary = str(atom.get('summary') or '').lower()
    markers = ('预计', '预测', '预期', '有望', '将', 'expected', 'forecast', 'projected', 'will')
    for marker in markers:
        if marker in prefix and (atom.get('information_type') == '事实数据' or marker not in summary):
            return (f"Source has forecast marker '{marker}' before the value, but the category is factual "
                    "or the summary omits the marker; review the classification and preserve the marker "
                    "and target period in the summary, or explain why not.")
    return None


def atom_issues(doc,e,ch,anchor_chunks,*,cells=None,strict_source_fields=True,
                unit_index=None):
    """Check one atom without imposing review coverage or corpus-wide uniqueness."""
    problems=[]
    bad=problems.append
    eid=e.get('id')
    if 'attribution' in e and not nonempty(e['attribution']): bad('invalid attribution')
    elif strict_source_fields and 'attribution' in e:
        heading = section_heading(doc['chunks'], e.get('chunk_id'))
        issuer = heading_provenance(heading)[0] if heading else None
        if (citing_institution(e['attribution'], issuer, e.get('original_institution')) != e['attribution']
                or not anchored_text(e, e['attribution'])):
            bad('attribution must be the citing report institution named by the section heading')
    if strict_source_fields and e.get('publication_date') is not None and not valid_publication_date(e['publication_date']):
        bad('invalid publication date')
    if 'report_title' in e and not anchored_text(e, e['report_title']):
        bad('report title must be supported by an exact source quote')
    if 'value_direction' in e and (e.get('value') is None or e['value_direction'] not in ('up', 'down', 'level')
                                   or e['value_direction'] != numeric_direction(e)):
        bad('value direction must match the numeric source occurrence')
    if e.get('event_time') is not None:
        event_time=e['event_time']
        if not nonempty(event_time): bad('invalid event time')
        elif not anchored_event_time(e):
            bad('event time must be supported by an exact source quote')
    for k in SOURCE_TEXT_FIELDS:
        if nonempty(e.get(k)) and not anchored_source_field(e, k, strict_source_fields=strict_source_fields):
            bad(k+' must be printed in the quote or a relation anchor such as the section heading')
    if IDENTITY_FIELDS & e.keys():
        if not IDENTITY_FIELDS <= e.keys(): bad('incomplete information identity')
        if e.get('source_id')!=source_id(e.get('source')): bad('invalid source ID')
        if not isinstance(e.get('claim_id'),str) or not re.fullmatch(r'C[0-9a-f]{24}',e['claim_id']): bad('invalid claim ID')
        if e.get('origin_id') is not None and (not isinstance(e['origin_id'],str) or not re.fullmatch(r'O[0-9a-f]{24}',e['origin_id'])):
            bad('invalid origin ID')
    if ch is None: bad('unknown chunk')
    else:
        if any(e.get(k)!=doc.get(k) for k in ('source','source_hash')) or e.get('location')!=ch['location']: bad('source/version/location mismatch')
        try:
            a,b=locate(ch['text'],e.get('quote'),e.get('quote_start'))
            if eid!=evidence_id(e): bad('invalid evidence ID')
            if e.get('value') is not None:
                v=e.get('value_literal')
                st=e.get('value_start')
                if not nonempty(v) or type(st) is not int or not a<=st<st+len(v)<=b or ch['text'][st:st+len(v)]!=v: bad('value span mismatch')
                anchors = e.get('relation_anchors', [])
                if unit_index is None and ch['kind'] in ('csv_row', 'tsv_row'):
                    unit_index = document_unit_index(doc, anchor_chunks.values())
                explicit = source_table_unit(ch, st, st+len(v), anchor_chunks.values(),
                                             anchors=anchors, unit_index=unit_index)
                unit = explicit[0] if explicit else None
                check_numeric(e,ch['text'],a,b,bad,ch['kind'],cells=cells, table_unit=unit,
                              local_anchors=unit_index.local_anchors(ch, anchors, st) if unit_index else None)
            elif e.get('value_literal') is not None or e.get('value_start') is not None:
                # Non-numeric table cells (e.g. 小幅增长) can have a literal anchor, not an invented number.
                v=e.get('value_literal')
                st=e.get('value_start')
                if not nonempty(v) or v!=e.get('qualifier') or e.get('unit') is not None or type(st) is not int or not a<=st<st+len(v)<=b or ch['text'][st:st+len(v)]!=v: bad('invalid qualitative value anchor')
                elif re.search(r'\d',v) or FRACTION_PATTERN.search(v): bad('numeric token cannot be a qualitative value anchor')
        except Exception as ex: bad(str(ex))
    anchors=e.get('relation_anchors',[])
    if not isinstance(anchors,list): bad('missing relation anchors')
    else:
        for anchor in anchors:
            try: locate(anchor_chunks[anchor['chunk_id']]['text'],anchor['quote'],quote_start=anchor.get('quote_start'))
            except Exception: bad('invalid relation anchor')
        if ch is not None:
            header=table_header(ch,e.get('quote_start'),anchor_chunks.values())
            if header is not None and header not in anchors: bad('table row evidence requires its exact header row anchor')
    if e.get('value') is not None:
        try:
            if {k:e.get(k) for k in ('value_min','value_max')}!=value_bounds(e['value']): bad('value_min/value_max must equal the bounds of value')
        except ValueError: pass
    elif 'value_min' in e or 'value_max' in e: bad('value bounds without numeric value')
    problems.extend(retained_field_issues(e))
    if 'web' in doc:
        expected={k:doc['web'].get(k) for k in ('url','title','publisher','publication_date','capture_kind')}
        if e.get('web_source')!=expected: bad('web provenance mismatch')
    elif 'web_source' in e: bad('unexpected web provenance')
    return problems


def validate(doc,bundle,*,parsed_checksum=None,anchor_chunks=None,checked_numbers=None,
             unit_index=None):
    errs=[]
    add=errs.append
    # Only retrieve's checked record loader supplies parsed_checksum. Direct callers validate the parse.
    if parsed_checksum is None:
        try: validate_parse(doc)
        except Exception as e: add(str(e))
        parsed_checksum=digest(canonical(doc))
    bundle_fields(bundle)
    chunks={c['chunk_id']:c for c in doc.get('chunks',[])}
    anchor_chunks = chunks if anchor_chunks is None else anchor_chunks
    if unit_index is None:
        unit_index = document_unit_index(doc, anchor_chunks.values())
    if doc.get('parse_status')!='parsed': add('incomplete source: '+str(doc.get('issues')))
    if bundle.get('atom_version')!=ATOM_VERSION or bundle.get('parse_checksum')!=parsed_checksum or bundle.get('retrieval_version')!=RETRIEVE_VERSION: add('bundle identity/version mismatch')
    method=bundle.get('review_method')
    if method not in ('same_context','independent_context'): add('missing/invalid review method')
    provenance=bundle.get('review_provenance',{})
    if not isinstance(provenance,dict) or not nonempty(provenance.get('origin')):
        add('missing review provenance origin')
        provenance={}
    if any(not nonempty(provenance[k]) for k in ('scope','first_context','second_context') if k in provenance): add('invalid review provenance metadata')
    if method=='independent_context':
        if not distinct_contexts(provenance): add('independent review requires distinct context identifiers')
    es=bundle.get('evidence',[])
    reviews=bundle.get('reviews',[])
    receipts={}
    if 'protocol' in provenance:
        if provenance['protocol'] != 'direct-review': add('unknown review protocol')
        for row in reviews:
            receipt=row.get('review_receipt')
            if not isinstance(receipt,str) or not re.fullmatch(r'[0-9a-f]{64}',receipt):
                add('missing/invalid agent review receipt: '+str(row.get('chunk_id')))
            else: receipts[row['chunk_id']]=receipt
        if set(receipts)!=set(chunks): add('agent receipt coverage mismatch')
    elif any('review_receipt' in row for row in reviews):
        add('agent review receipts require explicit protocol')
    byid={}
    bychunk=defaultdict(set)
    located=0
    cells_by_chunk={}
    for e in es:
        eid=e.get('id')
        cid=e.get('chunk_id')
        ch=chunks.get(cid)
        if ch is not None and e.get('value') is not None and cid not in cells_by_chunk:
            cells_by_chunk[cid]=numeric_cells(ch['text'],ch['kind'])
        # Accepted historical bundles retain their original source-field contract.
        # New candidates are checked strictly before sealing; host_context clears invalid
        # source fields supplied by external submitters.
        problems=atom_issues(doc,e,ch,anchor_chunks,cells=cells_by_chunk.get(cid),strict_source_fields=False,
                             unit_index=unit_index)
        if not nonempty(eid) or eid in byid: problems.insert(0,'missing or duplicate ID')
        else: byid[eid]=e
        if problems: errs.extend(f'{eid}: {x}' for x in problems)
        else: located+=1
        bychunk[cid].add(eid)
    seen=set()
    first_done=set()
    second_done=set()
    differences=0
    disposed={}
    open_questions=[]
    for r in reviews:
        cid=r.get('chunk_id')
        ch=chunks.get(cid)
        if not ch or cid in seen:
            add('unknown/duplicate review '+str(cid))
            continue
        seen.add(cid)
        if provenance.get('protocol')=='direct-review' and r.get('review_receipt')!=review_record_hash(r,[byid[eid] for eid in bychunk[cid]]):
            add('review record hash mismatch '+cid)
        sets=[]
        for name,done in [('first_pass',first_done),('second_pass',second_done)]:
            raw=r.get(name,{})
            cs=raw.get('candidates',[])
            if not isinstance(cs,list) or not all(nonempty(x) for x in cs) or len(set(cs))!=len(cs) or not nonempty(raw.get('reason')) or raw.get('decision')!=('include' if cs else 'exclude'):
                add('invalid/missing '+name+' '+cid)
                sets.append(set())
                continue
            sets.append(set(cs))
            done.add(cid)
        final=r.get('final_ids',[])
        if not isinstance(final,list) or not all(nonempty(x) for x in final) or len(set(final))!=len(final) or set(final)!=bychunk[cid]: add('final evidence mismatch '+cid)
        if sets[0]!=sets[1] or any(s!=set(final) for s in sets):
            differences+=1
            if not nonempty(r.get('resolution')): add('unresolved pass differences '+cid)
        rejected=(sets[0]|sets[1])-set(final)
        # Rejected IDs must resolve to a real source span and individual disposition.
        tracked=set()
        for candidate in r.get('rejected_candidates',[]):
            try:
                k=candidate['id']
                if k in tracked or k not in rejected or not all(nonempty(candidate.get(x)) for x in ('summary','reason')) or candidate.get('decision') not in ('exclude','replace'):
                    raise ValueError('invalid rejected candidate')
                locate(ch['text'],candidate['quote'],candidate['quote_start'])
                if candidate.get('decision')=='replace' and (not candidate.get('replacement_ids') or not set(candidate['replacement_ids'])<=set(final)):
                    raise ValueError('invalid replacement IDs')
                tracked.add(k)
            except Exception as exc: add('invalid rejected candidate '+cid+': '+str(exc))
        if tracked!=rejected: add('untraceable rejected candidates '+cid)
        if not set(final)<=sets[0]|sets[1]: add('final evidence missing from both passes '+cid)
        # Model-reported open questions are disclosed for the researcher, not a program gate.
        if not all(nonempty(x) for x in r.get('unresolved',[])): add('invalid unresolved note '+cid)
        open_questions.extend(dict(chunk_id=cid,reason=x) for x in r.get('unresolved',[]))
        for n in r.get('numeric_dispositions',[]):
            ident=(cid,n.get('start'),n.get('end'),n.get('token'))
            if type(n.get('start')) is not int or type(n.get('end')) is not int or ident in disposed or n.get('decision') not in ('metadata','context_only') or not nonempty(n.get('reason')): add('invalid/unresolved numeric disposition '+str(ident))
            elif unit_bearing(n.get('token')): add('unit-bearing number must be extracted as evidence, not '+n['decision']+' '+str(ident))
            elif table_value_cell(ch,n['start'],anchor_chunks.values()): add('table data cell under an exact header must be extracted as evidence, not '+n['decision']+' '+str(ident))
            disposed[ident]=n
    if seen!=set(chunks): add('missing review rows')
    if first_done!=set(chunks) or second_done!=set(chunks): add('incomplete pass coverage')
    numbers=(checked_numbers if checked_numbers is not None else
             number_candidates(list(chunks.values()),es))
    need={(n['chunk_id'],n['start'],n['end'],n['token']) for n in numbers if not n['evidence_ids']}
    if set(disposed)!=need: add('unadjudicated or extra numeric dispositions: missing '+str(len(need-set(disposed)))+', extra '+str(len(set(disposed)-need)))
    status='blocked' if errs else ('passed' if method=='independent_context' and not open_questions else 'provisional')
    return dict(status=status,review_method=method,expected_chunks=len(chunks),first_pass_chunks=len(first_done),second_pass_chunks=len(second_done),evidence_count=len(es),located_evidence=located,pass_differences=differences,numeric_candidates=len(numbers),numeric_mapped=len(numbers)-len(need),numeric_disposed=len(need&set(disposed)),issues=errs,source_truth='unverified',**({'unresolved': open_questions} if open_questions else {}),**({'review_receipts': receipts} if 'protocol' in provenance else {}))
