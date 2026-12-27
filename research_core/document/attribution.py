"""Document attribution: claim support, direction and the institution a statement is credited to."""
import re
import unicodedata
from decimal import Decimal, localcontext

from research_core.common import nonempty
from research_core.numbers import NUM, normalize_number
from research_core.document.syntax import CELL_SEPARATOR, require
from research_core.document.values import known


REPORTING = re.compile(r'(?:预计|预测|预期|认为|指出|表示|估计|强调|警告|提示|判断|测算|称)')


# A hyphen after a number or percent sign joins a range (3%-4%, 2026-2027); it is not a minus sign.
AMOUNT = re.compile(r'(?<![A-Za-z\d.])(?<![\d.%％])' + NUM)



INTERNAL_PROSE = re.compile(r'短证据\s*ID|\bevidence_ids\b|(?:原句|原文)未明示(?:地域|范围)|按正文归属为'
                            r'|@E\d+\b|\bE[0-9a-f]{6,23}\b', re.I)


def amount_tokens(text):
    normalized = unicodedata.normalize('NFKC', text)
    return [Decimal(normalize_number(match[0])) for match in AMOUNT.finditer(normalized)]


MAGNITUDES = {'千': 10**3, '万': 10**4, '百万': 10**6, '亿': 10**8,
              '十亿': 10**9, '万亿': 10**12, 'thousand': 10**3,
              'million': 10**6, 'billion': 10**9, 'trillion': 10**12}
MAGNITUDE = re.compile(r'\s*(万亿|十亿|百万|千|万|亿|thousand\b|million\b|billion\b|trillion\b)', re.I)


# Sources spell out cardinals and months that a Chinese sentence writes in digits.
ONES = ('one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine')
TEENS = ('ten', 'eleven', 'twelve', 'thirteen', 'fourteen', 'fifteen', 'sixteen', 'seventeen', 'eighteen', 'nineteen')
TENS = ('twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy', 'eighty', 'ninety')
CARDINAL = re.compile(rf'\b(?:({"|".join(TENS)})(?:[- ]({"|".join(ONES)}))?|({"|".join(TEENS + ONES[1:])}))\b', re.I)
MONTHS = ('January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October',
          'November', 'December')
# Accounting tables print a negative number in parentheses.
BRACKETED = re.compile(r'\(\s*(' + NUM + r')\s*[%％]?\s*\)')


def digits(match):
    tens, unit, single = (word.casefold() if word else None for word in match.groups())
    if single:
        return str((('zero', *ONES, *TEENS)).index(single))
    return str((TENS.index(tens) + 2) * 10 + (ONES.index(unit) + 1 if unit else 0))


def printed_amounts(text):
    """The quantities a source prints, including spelled-out cardinals and bracketed negatives."""
    text = CARDINAL.sub(digits, unicodedata.normalize('NFKC', text or ''))
    negatives = (-value for match in BRACKETED.finditer(text) for value in scaled_amounts(match[1]))
    return set(scaled_amounts(text)) | set(negatives)


def scaled_amounts(text, unit=None):
    """Numbers as exact quantities, applying an explicitly printed magnitude or the value's unit."""
    text = unicodedata.normalize('NFKC', text or '')
    unit = unicodedata.normalize('NFKC', unit or '')
    # "USD million" states the magnitude after the currency; "per thousand" is a rate, not a magnitude.
    fallback = next((found for found in MAGNITUDE.finditer(unit)
                     if not re.search(r'(?:per|每)\s*$', unit[:found.start(1)], re.I)), None)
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


def validate_claim_support(text, refs, evidence, label, *, calculations=(), tabular=None):
    tabular = CELL_SEPARATOR in text if tabular is None else tabular
    rows = [evidence[eid] for eid in refs]
    # Verbatim context counts: table-row years live in the header anchor, a report's month in its release date.
    sources, supported = [], set()
    for row in rows:
        context = [source for source in (row.get('quote'), row.get('reference_period'), row.get('report_title'),
                                         *(a['quote'] for a in row.get('relation_anchors', ()))) if source]
        sources.extend(context)
        local = set().union(*map(printed_amounts, context))
        literal = str(row.get('value_literal') or row.get('value') or '')
        raw, scaled = printed_amounts(literal), set(scaled_amounts(literal, row.get('unit')))
        # A sentence states the magnitude itself; a table cell's magnitude stands in its column header.
        if raw != scaled and not tabular:
            local -= raw
        elif tabular:
            local |= raw
        supported |= local | scaled
        # "下降15%" is recorded as -15, so the signed form states the same value.
        if (value := str(row.get('value'))).startswith(('-', '−')):
            supported.update(scaled_amounts(value, row.get('unit')))
    supported |= {Decimal(part) for row in rows for part in re.findall(r'\d+', known(row.get('publication_date')) or '')}
    if calculations:
        from research_core.document.calculation import calculate
        for formula in calculations:
            result = calculate(formula, refs, evidence)
            unit = evidence[formula['operands'][0]['evidence_id']].get('unit')
            supported.add(Decimal(result))
            supported.update(scaled_amounts(result, unit))
    # An unsigned number may state a decline ("下降11%" for -11.0); the direction is the review's to judge.
    supported |= {-number for number in supported if number < 0}
    months = {MONTHS.index(name) + 1 for source in sources for name in MONTHS
              if re.search(rf'\b{name}\b', source)}
    unsupported = [number for number in scaled_amounts(text)
                   if number not in supported
                   and not (number in months and re.search(rf'(?<![\d.]){number}\s*月', text))]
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



CLAUSE = re.compile(r'[，,；;：:。]')



def clause_around(segment, start, end):
    """The clause of a segment containing the span start..end."""
    left = max((m.end() for m in CLAUSE.finditer(segment, 0, start)), default=0)
    right = next((m.start() for m in CLAUSE.finditer(segment, end)), len(segment))
    return segment[left:right]
