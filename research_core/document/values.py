"""Document values: quoted values, periods, citations and release dates stated in claim text."""
import re
from datetime import date

from research_core.common import nonempty
from research_core.numbers import literal_number_pattern
from research_core.document.syntax import EID, ids, require


MARKDOWN_LITERAL = re.compile(r'([\\`*_\[\]<>|])')
# A bare web address is shown and linked as written: an escape inside one would break the link.
WEB_ADDRESS = re.compile(r"(https?://[\w.~:/?#@!$&'*+,;=()%-]*(?:[^\W_]|[/#=&%+@()-]))")


def escape_outside_addresses(text, marks):
    """Backslash-escape the marks of Markdown text everywhere but inside a web address."""
    return ''.join(part if index % 2 else marks.sub(r'\\\1', part)
                   for index, part in enumerate(WEB_ADDRESS.split(str(text))))


def md_literal(text):
    """External text (titles, authors, limitations, notes) as literal Markdown, safe inside table cells."""
    return escape_outside_addresses(text, MARKDOWN_LITERAL)


def value_pattern(row):
    """The atom's complete value literal, not a substring of a longer number (5% inside 15%)."""
    return literal_number_pattern(row['value_literal'])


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


def stated_values(text, row):
    """Occurrences of the row's complete value whose following unit suffix fits the row's unit."""
    return [match for match in value_pattern(row).finditer(text)
            if unit_compatible(VALUE_UNIT.match(text, match.end()), row)]


def claim_citations(claim, evidence, statement=None):
    refs = ids(claim['evidence_ids'], EID, 'claim')
    require(refs <= evidence.keys(), 'unknown claim evidence')
    return ''.join('[' + eid + ']' for eid in claim['evidence_ids'])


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
