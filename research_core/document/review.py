"""Document review: reconciliation of review findings with the draft and reader-facing finding text."""
import re

from research_core.common import key, load_record, nonempty
from research_core.document.syntax import EID, ID_RUN, OMISSION_PREFIX, UNIT_PREFIX, strings
from research_core.document.values import known, period_conflict
from research_core.document.attribution import INTERNAL_PROSE, clause_around


REVIEW_PREFIX = 'AI 复核未决，待研究者复核：'

REPEAT_PREFIX = {
    True: '跨节重复数据未能修复，待研究者复核：',
    False: 'Unresolved repeated data across sections, for researcher review: ',
}


TRACKED_FINDING = '【意见 '


# Publications marked with this format mirror their open review findings in review.unresolved.
REVIEW_DISCLOSURE = 'reconciled'


ABSENCE = re.compile(r'(?:未提供|缺少|缺乏|没有)([^。；;]{2,90}?)(?:的)?(?:直接)?(?P<kind>数据|证据)')


# Evidence that itself reports the gap (资本充足率数据尚未公布) does not supply what is missing.
UNAVAILABLE = re.compile(r'未公布|尚未(?:公布|发布|披露)|未披露|未发布|没有(?:公布|数据)|缺乏数据|无法获得|不可得')


MISSING_ASSERTION = re.compile(r'重要遗漏|遗漏清单|漏掉|正文(?:没有|未列出|未纳入)')


# A rejected revision names the evidence it would have dropped; once the kept body cites all of it, the notice is stale.
REVISION_LOST_EVIDENCE = 'The revision removed important evidence that the accepted body included'


def without_resolved_losses(limitations, dispositions):
    """Reader-facing limitations minus lost-evidence notices whose evidence the body now includes (storage is unchanged)."""
    def resolved(text):
        refs = set(re.findall(EID, text))
        return (REVISION_LOST_EVIDENCE in text and bool(refs)
                and all(dispositions.get(eid, {}).get('status') == 'included' for eid in refs))
    return [text for text in limitations if not resolved(text)]


def without_internal(text):
    """Drop only the sentences that carry internal wording; an empty result means nothing reader-facing is left."""
    if text.startswith(REVIEW_PREFIX + TRACKED_FINDING) or not INTERNAL_PROSE.search(text):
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
        # A doubted-unit notice quotes the source verbatim; it is never reworded or dropped here.
        if text.startswith(tuple(UNIT_PREFIX.values())):
            kept.append(text)
            continue
        if not (text := without_internal(text)):
            continue
        if text.startswith(REVIEW_PREFIX):
            finding = text.removeprefix(REVIEW_PREFIX)
            if not finding.startswith(TRACKED_FINDING) and MISSING_ASSERTION.search(finding):
                # The identified omission precedes any comparison with what was already in the body.
                omission = re.split(r'[；;。]|虽然|但正文', finding, maxsplit=1)[0]
                refs = set(re.findall(EID, omission))
                if not refs:
                    refs = set(re.findall(EID, finding))
                if refs and refs <= covered:
                    continue
            unresolved.append(finding)
        elif not text.startswith((*OMISSION_PREFIX.values(), *REPEAT_PREFIX.values())) and (gap := ABSENCE.search(text)):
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
    (re.compile(r'\brepeated quantitative fact across sections\b'), '多个章节重复陈述同一数据'),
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


UNIT_TOPIC = ('单位待核', 'Units to verify')


REVIEW_TOPIC = ('AI 复核未决意见（研究者确认交付时已知）', 'Open AI review findings (known at delivery)')


PROCESS_TOPIC = ('综合过程说明', 'Synthesis process')


def review_positions(checkpoint, parsed, task):
    """Resolve saved partition and block indices through the assembled draft receipt."""
    from research_core.document.compose import paragraph_blocks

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
    blocks_by_section = {}
    for index in indices:
        if type(index) is not int or not 0 <= index < len(hashes):
            continue
        # A section whose saved blocks no longer match the receipt cannot establish a position.
        try:
            record = load_record(checkpoint / f'section-{index}.json')
            section = record['result']
            if key(section) == hashes[index]:
                blocks_by_section[index] = {
                    row['id']: block for row, block in zip(section['candidate']['paragraphs'],
                                                           paragraph_blocks(section['draft'], task), strict=True)
                }
        except (OSError, ValueError, TypeError, KeyError, IndexError):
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


def reader_terms(text, positions=None, *, rejected_section=False):
    """Replace contract and reviewer terms outside quoted source text."""
    pieces = QUOTED.split(text)
    positions = positions or {}

    def target(match, base):
        section, block = (max(0, int(index) - base) for index in match.groups()[:2])
        claim = max(0, int(match[3]) - base) + 1 if match[3] else None
        return review_target(section, block, positions, claim)

    def block_target(match):
        if match[3] is not None:
            return review_target(int(match[3]), int(match[1]), positions) + '：'
        if match[2]:
            return '第' + '、'.join(str(int(pid[1:])) for pid in match[2].split(',')) + '段：'
        return f'正文块 {int(match[1]) + 1}：'

    for index in range(0, len(pieces), 2):
        pieces[index] = ZERO_BASED_SECTION.sub(lambda match: f'第{int(match[1]) + 1}节', pieces[index])
        for pattern, base in REVIEW_TARGETS:
            pieces[index] = pattern.sub(lambda match: target(match, base), pieces[index])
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
            topic, text = REVIEW_TOPIC, finding_text(text[len(REVIEW_PREFIX):])
        else:
            topic = next((labels for pattern, labels in LIMITATION_TOPICS if pattern.search(text)), OTHER_TOPIC)
        if zh and (is_review or '保留原稿：' in text or '已保留复核前原稿：' in text):
            text = review_notice(text, positions)
        text = located(text, locate)
        groups.setdefault(topic, []).append(text if text.endswith(('。', '！', '？', '.', '!', '?'))
                                            else text + ('。' if zh else '.'))
    if notices:
        groups[PROCESS_TOPIC] = list(notices)
    order = [UNIT_TOPIC] + [labels for _, labels in LIMITATION_TOPICS] + [OTHER_TOPIC, OMITTED_TOPIC, REVIEW_TOPIC,
                                                                          PROCESS_TOPIC]
    return [dict(topic=topic[language], items=list(dict.fromkeys(groups[topic]))) for topic in order if topic in groups]
