"""Document values: quoted values, periods, citations and release dates stated in claim text."""
import re
import unicodedata
from datetime import date

from research_core.common import nonempty
from research_core.numbers import NUM, normalize_number
from research_core.document.syntax import EID, ids, require


MARKDOWN_LITERAL = re.compile(r'([\\`*_\[\]<>|])')


def md_literal(text):
    """External text (titles, authors, limitations, notes) as literal Markdown, safe inside table cells."""
    return MARKDOWN_LITERAL.sub(r'\\\1', str(text))


def quote_span(row):
    return row['source'], row['location'], row.get('quote_start'), row['quote']


def value_pattern(row):
    """The atom's complete value literal, not a substring of a longer number (5% inside 15%)."""
    literal = row['value_literal']
    def variants(match):
        value = normalize_number(match.group())
        sign = ''
        if value[:1] in ('+', '-'):
            sign, value = ('[-−]' if value[0] == '-' else r'\+'), value[1:]
        whole, dot, decimal = value.partition('.')
        if len(whole) > 3:
            first = len(whole) % 3 or 3
            groups = [whole[:first], *(whole[i:i+3] for i in range(first, len(whole), 3))]
            whole = r'[,， \u00a0\u202f\u2009]?'.join(groups)
        return sign + whole + (r'[.．]' + decimal if dot else '')
    pieces, end = [], 0
    for match in re.finditer(NUM, literal):
        pieces.extend((re.escape(literal[end:match.start()]), variants(match)))
        end = match.end()
    pieces.append(re.escape(literal[end:]))
    return re.compile(r'(?<![\d.\-−])' + ''.join(pieces) + r'(?!\d|\.\d)')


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


def fact_text(value):
    return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', known(value) or '').casefold())


VALUE_UNIT = re.compile(r'[%％‰]|/[^\s，,；;：:。（()）、]{1,4}')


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
