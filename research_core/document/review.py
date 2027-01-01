"""Document review: reconciliation of review findings with the draft and reader-facing finding text."""
import re

from research_core.common import key, load_record
from research_core.document.syntax import EID, ID_RUN, OMISSION_PREFIX, UNIT_PREFIX, strings


REVIEW_PREFIX = 'AI 复核未决，待研究者复核：'

TRACKED_FINDING = '【意见 '


# Publications marked with this format mirror their open review findings in review.unresolved.
REVIEW_DISCLOSURE = 'reconciled'



def without_resolved_losses(limitations, dispositions):
    return list(limitations)


def without_internal(text):
    return re.sub(r'\bE[0-9a-f]{6,24}\b|@E\d+\b|\bevidence_ids\b', '', text, flags=re.I).strip()


def reconcile_review(limitations, review, covered, evidence):
    """Preserve disclosures and mirror open findings into the review record."""
    kept = strings(limitations, 'limitations', allow_empty=True)
    unresolved = [text.removeprefix(REVIEW_PREFIX) for text in kept if text.startswith(REVIEW_PREFIX)]
    return list(kept), {**review, 'unresolved': unresolved}


# Schema words and reviewer IDs that AI review notes borrow from the synthesis contract.
REVIEW_TARGETS = (
    (re.compile(r'(?i)section\s+(\d+)\s*[,，]\s*block\s+(\d+)(?:\s*[,，]\s*(?:claim|论断)\s*(\d+))?'), 0),
    (re.compile(r'第\s*(\d+)\s*节\s*第\s*(\d+)\s*块(?:\s*第\s*(\d+)\s*条)?'), 1),
)
# Reviewer free text counts sections from 0 (the contract's section indices); researchers count from 1.
# A parenthesized 第N节 is already numbered for readers (program-written notes).
ZERO_BASED_SECTION = re.compile(r'(?<!（)第(\d+)节(?!\s*第\s*\d+\s*块)')
DIAGNOSTIC_BLOCK = re.compile(r'\bblock:(\d+)(?:/(P\d+(?:,P\d+)*))?(?:@(\d+))?:\s*')
DIAGNOSTIC_PARAGRAPH = re.compile(r'\b(P\d+)@(\d+)/B(\d+|\?)')
PARAGRAPH_REFERENCE = re.compile(r'(?<![A-Za-z0-9_])P0*(\d+)(?![A-Za-z0-9_])')
READER_TERMS = (
    (re.compile(r'The revision removed important evidence that the accepted body included\.\s*'
                r'Keep each item in the body with its attribution:\s*'),
     '修订遗漏了原稿已引用的重要证据，请核对正文中的证据及其来源：'),
    (re.compile(r'\bunknown claim evidence\b'), '论断引用了本次选证范围外的证据'),
    (re.compile(r'\bunsupported numbers in cited sentence\b'), '引用的原文未支持句中的数值'),
    (re.compile(r'\bvalue direction contradicts cited evidence\b'), '句中的数值变化方向与引用原文不一致'),
    (re.compile(r'\bcited material institution does not match cited evidence\b'), '引用资料的机构与原文证据不一致'),
    (re.compile(r'\binvalid ID:\s*claim evidence\b'), '论断的证据引用编号格式有误'),
    (re.compile(r'peer_sections'), '同主题段落'),
    (re.compile(r'(?<![A-Za-z_])claims?(?![A-Za-z_])'), '论断'),
    (re.compile(r'(?<![A-Za-z_])notes?(?![A-Za-z_])'), '附注'),
    (re.compile(r'(?<![A-Za-z0-9_])A(\d+)(?![A-Za-z0-9_])'), r'原文核对意见\1'),
    (re.compile(r'(?<![A-Za-z0-9_])B(\d+)(?![A-Za-z0-9_])'), r'推理审查意见\1'),
)


# Quoted source text is reproduced verbatim, never rewritten.
QUOTED = re.compile(r'(“[^”]*”|「[^」]*」|‘[^’]*’|"[^"]*")')


PRESCRIPTION = re.compile(r'^(?:应当?|建议|需要|需|须|宜|请|可改为|改为|Should|Recommend)')


# A trailing repair clause: "…，属口径矛盾，应统一为…" keeps the defect and drops the instruction.
PRESCRIPTION_CLAUSE = re.compile(r'[，；,;]\s*(?:应当?|建议|需要|需|须|宜|请|可改为|改为)')


OTHER_TOPIC = ('数据缺口与不确定性', 'Data gaps and uncertainty')


OMITTED_TOPIC = ('未纳入的重要证据', 'Important evidence omitted')


UNIT_TOPIC = ('单位待核', 'Units to verify')


REVIEW_TOPIC = ('AI 复核未决意见（研究者确认交付时已知）', 'Open AI review findings (known at delivery)')


PROCESS_TOPIC = ('综合过程说明', 'Synthesis process')


def review_positions(checkpoint, parsed, task):
    """Resolve saved partition and block indices through the assembled draft receipt."""
    path = checkpoint / 'mapping.json'
    if not path.is_file():
        return {}
    try:
        receipt = load_record(path)
        mapping = receipt['paragraphs']
        hashes = receipt['section_hashes']
        indices = {row['section'] for row in mapping.values()}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}
    sections = {}
    for index in indices:
        if type(index) is not int or not 0 <= index < len(hashes):
            continue
        # A section whose saved blocks no longer match the receipt cannot establish a position.
        try:
            record = load_record(checkpoint / f'section-{index}.json')
            section = record['result']
            if key(section) == hashes[index]:
                sections[index] = section
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            continue
    return paragraph_positions(parsed, mapping, sections, task)


def paragraph_positions(parsed, mapping, sections, task):
    """{(section index, draft block): (page section number, paragraph numbers)} of an assembled draft."""
    from research_core.document.compose import paragraph_blocks

    blocks_by_section = {}
    for index, section in sections.items():
        try:
            blocks_by_section[index] = {
                row['id']: block for row, block in zip(section['candidate']['paragraphs'],
                                                       paragraph_blocks(section['draft'], task), strict=True)
            }
        except (ValueError, TypeError, KeyError, IndexError):
            continue
    positions = {}
    heading = 0
    for kind, row in parsed['order']:
        if kind == 'heading' and row['level'] == 2:
            heading += 1
        elif kind == 'block' and (mapped := mapping.get(row)):
            section = mapped['section']
            block = blocks_by_section.get(section, {}).get(mapped['paragraph'])
            if block is not None:
                positions.setdefault((section, block), (heading, []))[1].append(int(row[1:]))
    return positions


def review_target(section, block, positions, claim=None):
    if position := positions.get((section, block)):
        heading, paragraphs = position
        return ((f'第{heading}节' if heading else '') + '第' + '、'.join(map(str, paragraphs)) + '段'
                + (f'第{claim}句' if claim and len(paragraphs) == 1 else ''))
    return f'分区 {section + 1} 正文块 {block + 1}' + (f' 第{claim}条论断' if claim else '')


def reader_numbering(text, positions=None):
    """A reviewer's 0-based contract sections and blocks as readers count them; wording and quotes stay."""
    pieces = QUOTED.split(text)
    positions = positions or {}

    def target(match, base):
        section, block = (max(0, int(index) - base) for index in match.groups()[:2])
        claim = max(0, int(match[3]) - base) + 1 if match[3] else None
        return review_target(section, block, positions, claim)

    for index in range(0, len(pieces), 2):
        pieces[index] = ZERO_BASED_SECTION.sub(lambda match: f'第{int(match[1]) + 1}节', pieces[index])
        for pattern, base in REVIEW_TARGETS:
            pieces[index] = pattern.sub(lambda match: target(match, base), pieces[index])
    return ''.join(pieces)


def reader_terms(text, positions=None, *, rejected_section=False):
    """Replace contract and reviewer terms outside quoted source text."""
    positions = positions or {}
    pieces = QUOTED.split(reader_numbering(text, positions))

    def block_target(match):
        if match[3] is not None:
            return review_target(int(match[3]), int(match[1]), positions) + '：'
        if match[2]:
            return '第' + '、'.join(str(int(pid[1:])) for pid in match[2].split(',')) + '段：'
        return f'正文块 {int(match[1]) + 1}：'

    for index in range(0, len(pieces), 2):
        pieces[index] = DIAGNOSTIC_BLOCK.sub(block_target, pieces[index])
        pieces[index] = DIAGNOSTIC_PARAGRAPH.sub(
            lambda match: review_target(int(match[2]), int(match[3]), positions)
            if match[3] != '?' else f'分区 {int(match[2]) + 1} 修订位置待核对', pieces[index])
        for pattern, replacement in READER_TERMS:
            pieces[index] = pattern.sub(replacement, pieces[index])
        pieces[index] = PARAGRAPH_REFERENCE.sub('修订位置待核对' if rejected_section else r'第\1段', pieces[index])
    return ''.join(pieces)


def locate_review_blocks(text, paragraph_blocks, *, section=None):
    """Record block locations and retain the original diagnostic for technical details."""
    by_block = {}
    for index, block in enumerate(paragraph_blocks, 1):
        by_block.setdefault(block, []).append(f'P{index:03}')

    def mapped(match):
        if match[1] is None:
            if section is None:
                return match[0]
            index = int(match[2]) - 1
            block = paragraph_blocks[index] if 0 <= index < len(paragraph_blocks) else '?'
            return f'{match[0]}@{section}/B{block}'
        paragraphs = by_block.get(int(match[1]), [])
        local = '/' + ','.join(paragraphs) if paragraphs else ''
        partition = f'@{section}' if section is not None else ''
        return f'block:{match[1]}{local}{partition}:'

    return re.sub(r'\bblock:(\d+):|\bP(\d{3,})\b', mapped, text)


def without_review_partition(text):
    """Reconstruct a diagnostic as written by older mapping receipts."""
    text = re.sub(r'(\bblock:\d+(?:/P\d+(?:,P\d+)*)?)@\d+:', r'\1:', text)
    return DIAGNOSTIC_PARAGRAPH.sub(r'\1', text)


def without_review_locations(text):
    """Recover the original diagnostic, including for older synthesis receipts."""
    return re.sub(r'(\bblock:\d+)/(?:P\d+)(?:,P\d+)*:', r'\1:', without_review_partition(text))


def review_notice(text, positions=None):
    """Localize saved program diagnostics before they reach a review or delivery page."""
    prefix, sep, detail = text.partition('保留原稿：')
    rejected_section = bool(sep) and prefix.endswith(
        ('复核修订未通过程序校验，', 'AI 语义审查意见的定向修改未通过程序校验，'))
    if rejected_section:
        # Old local diagnostics contain paragraph numbers from the discarded revision.
        parts = QUOTED.split(detail)
        for index in range(0, len(parts), 2):
            parts[index] = DIAGNOSTIC_BLOCK.sub(lambda m: f'block:{m[1]}: ' if m[3] is None else m[0], parts[index])
        text = prefix + sep + ''.join(parts)
    text = reader_terms(text, positions, rejected_section=rejected_section)
    prefix, sep, detail = text.partition('保留原稿：')
    if not sep:
        prefix, sep, detail = text.partition('已保留复核前原稿：')
    if sep and re.search(r'^[A-Za-z ]{8,}(?:\s|[:.])', detail):
        evidence = list(dict.fromkeys(re.findall(EID, detail)))
        return prefix + sep + '修订未通过正文或引用校验' + ('，涉及证据 ' + '、'.join(evidence) if evidence else '')
    return text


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


def located(text, locate):
    """Reader text with each run of evidence IDs replaced by its distinct source positions."""
    def positions(run):
        return '、'.join(dict.fromkeys(locate(eid) for eid in re.findall(EID, run[0])))
    return ID_RUN.sub(positions, text)


def limitation_groups(limitations, notices, locate, zh, positions=None):
    """Group limitations by topic for the reader; evidence IDs become source positions."""
    language = 0 if zh else 1
    groups = {}
    for text in limitations:
        is_review = text.startswith(REVIEW_PREFIX)
        if text.startswith(UNIT_PREFIX[zh]):
            topic, text = UNIT_TOPIC, text[len(UNIT_PREFIX[zh]):]
        elif text.startswith(OMISSION_PREFIX[zh]):
            topic, text = OMITTED_TOPIC, text[len(OMISSION_PREFIX[zh]):]
        elif is_review:
            topic, text = REVIEW_TOPIC, text[len(REVIEW_PREFIX):]
            if zh:
                text = reader_numbering(text, positions)
        else:
            topic = OTHER_TOPIC
        text = located(text, locate)
        groups.setdefault(topic, []).append(text if text.endswith(('。', '！', '？', '.', '!', '?'))
                                            else text + ('。' if zh else '.'))
    if notices:
        groups[PROCESS_TOPIC] = list(notices)
    order = [UNIT_TOPIC, OTHER_TOPIC, OMITTED_TOPIC, REVIEW_TOPIC, PROCESS_TOPIC]
    return [dict(topic=topic[language], items=groups[topic]) for topic in order if topic in groups]
