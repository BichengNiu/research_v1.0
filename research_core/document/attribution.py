"""Document attribution: claim support, direction and the institution a statement is credited to."""
import re
import unicodedata
from decimal import Decimal, localcontext
from difflib import SequenceMatcher

from research_core.common import nonempty
from research_core.numbers import NUM, normalize_number
from research_core.document.syntax import ID_RUN, require
from research_core.document.values import VALUE_UNIT, fact_text, known, period_conflict, stated_values, states_period


REPORTING = re.compile(r'(?:预计|预测|预期|认为|指出|表示|估计|强调|警告|提示|判断|测算|称)')


# A hyphen after a number or percent sign joins a range (3%-4%, 2026-2027); it is not a minus sign.
AMOUNT = re.compile(r'(?<![A-Za-z\d.])(?<![\d.%％])' + NUM)


CITED_MATERIAL = re.compile(r'[（(](?:所引资料[：:]|cited material:)\s*([^）)]+)[）)]', re.I)


INTERNAL_PROSE = re.compile(r'短证据\s*ID|\bevidence_ids\b|(?:原句|原文)未明示(?:地域|范围)|按正文归属为'
                            r'|@E\d+\b|\bE[0-9a-f]{6,23}\b', re.I)


def amount_tokens(text):
    normalized = unicodedata.normalize('NFKC', text)
    return [Decimal(normalize_number(match[0])) for match in AMOUNT.finditer(normalized)]


MAGNITUDES = {'千': 10**3, '万': 10**4, '百万': 10**6, '亿': 10**8,
              '十亿': 10**9, '万亿': 10**12, 'thousand': 10**3,
              'million': 10**6, 'billion': 10**9, 'trillion': 10**12}
MAGNITUDE = re.compile(r'\s*(万亿|十亿|百万|千|万|亿|thousand\b|million\b|billion\b|trillion\b)', re.I)


def scaled_amounts(text, unit=None):
    """Numbers as exact quantities, applying an explicitly printed magnitude or the value's unit."""
    text = unicodedata.normalize('NFKC', text or '')
    fallback = MAGNITUDE.match(unicodedata.normalize('NFKC', unit or ''))
    matches = list(AMOUNT.finditer(text))
    result = []
    for match in matches:
        magnitude = MAGNITUDE.match(text, match.end())
        # A unit field belongs to the atom's one value, never to unrelated years in the quote.
        if not magnitude and len(matches) == 1:
            magnitude = fallback
        factor = MAGNITUDES[magnitude[1].lower()] if magnitude else 1
        number = Decimal(normalize_number(match[0]))
        with localcontext() as context:
            context.prec = len(number.as_tuple().digits) + 13
            result.append(number * factor)
    return result


def valid_source_name(text):
    return (text.casefold().strip(' ：:') not in {'报告', '该报告', '未知', 'report', 'unknown'}
            and not text.rstrip().endswith(('：', ':'))
            # A reporting verb left on the name (Emirates NBD认为) is quoted wording, not an institution.
            and not REPORTING.search(text.rstrip()[-2:]))


def validate_claim_support(text, refs, evidence, label, *, calculations=()):
    require(not INTERNAL_PROSE.search(text) and not ID_RUN.search(text), label + ': internal wording in claim')
    rows = [evidence[eid] for eid in refs]
    names = credit_labels(rows)
    for match in CITED_MATERIAL.finditer(text):
        claimed = {fact_text(name) for name in re.split(r'[、;；]', match[1])}
        require(claimed <= names, label + ': cited material institution does not match cited evidence')
    # Verbatim context counts: table-row years live in the header anchor, a report's month in its release date.
    supported = set()
    for row in rows:
        local = {number for source in (row.get('quote'), row.get('reference_period'), row.get('report_title'),
                                       *(a['quote'] for a in row.get('relation_anchors', ())))
                 for number in scaled_amounts(source)}
        literal = row.get('value_literal') or row.get('value') or ''
        raw = scaled_amounts(literal)
        scaled = scaled_amounts(literal, row.get('unit'))
        if raw != scaled:
            local.difference_update(raw)
        supported.update(local | set(scaled))
    supported |= {Decimal(part) for row in rows for part in re.findall(r'\d+', known(row.get('publication_date')) or '')}
    if calculations:
        from research_core.document.calculation import calculate
        for formula in calculations:
            result = calculate(formula, refs, evidence)
            unit = evidence[formula['operands'][0]['evidence_id']].get('unit')
            supported.add(Decimal(result))
            supported.update(scaled_amounts(result, unit))
    unsupported = [number for number in scaled_amounts(text) if number not in supported]
    require(not unsupported, label + ': unsupported numbers in cited sentence: ' + ', '.join(map(str, unsupported)))



def names_institution(statement, institution, quote=''):
    """Each 、-joined institution must be named by its recorded name, bracketed alias or base name,
    or by the Chinese short form a quote uses as its designation instead (惠誉预计… for 惠誉评级)."""
    norm = lambda value: re.sub(r'\s+', '', value).casefold()
    text, source = norm(statement), norm(quote)
    def short_form(name):
        # Only a quote that never writes the full name uses a short form: the longest leading Chinese
        # prefix that the quote follows with a reporting verb, so 世界 in 世界经济 is not the 世界银行.
        if name in source:
            return None
        lead = re.match(r'[\u4e00-\u9fff]*', name).group()
        return next((lead[:size] for size in range(min(len(lead), len(name) - 1), 1, -1)
                     if re.search(re.escape(lead[:size]) + REPORTING.pattern, source)), None)
    def named(part):
        names = [norm(name) for name in (part, re.sub(r'[（(][^）)]*[）)]', '', part),
                                         *re.findall(r'[（(]([^）)]+)[）)]', part))]
        return any(len(name) >= 2 and (name in text or ((short := short_form(name)) is not None and short in text))
                   for name in names)
    return all(named(part.strip()) for part in institution.split('、') if part.strip())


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


def clause_around(segment, start, end):
    """The clause of a segment containing the span start..end."""
    left = max((m.end() for m in CLAUSE.finditer(segment, 0, start)), default=0)
    right = next((m.start() for m in CLAUSE.finditer(segment, end)), len(segment))
    return segment[left:right]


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
