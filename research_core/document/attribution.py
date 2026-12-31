"""Document attribution: claim support, direction and the institution a statement is credited to."""
import math
import re
import unicodedata
from decimal import Decimal, localcontext
from pathlib import PurePath

from research_core.numbers import NUM, normalize_number
from research_core.document.syntax import CELL_SEPARATOR, require
from research_core.document.values import known


REPORTING = re.compile(r'(?:预计|预测|预期|认为|指出|表示|估计|强调|警告|提示|判断|测算|称)')


# A hyphen after a number or percent sign joins a range (3%-4%, 2026-2027); it is not a minus sign.
AMOUNT = re.compile(r'(?<![A-Za-z\d.])(?<![\d.%％])' + NUM)


def amount_tokens(text):
    normalized = unicodedata.normalize('NFKC', text)
    return [Decimal(normalize_number(match[0])) for match in AMOUNT.finditer(normalized)]


# A Chinese magnitude is the product of its characters (千万, 百亿, 万亿). A lone 千 before a metric symbol is the
# unit prefix kilo (千瓦, 千克), not a multiplier.
MAGNITUDE = re.compile(r'\s*([十百千]?(?:万亿|亿|万)|千(?![瓦克米卡伏焦帕赫])|thousand\b|million\b|billion\b|trillion\b)', re.I)
MAGNITUDES = {'十': 10, '百': 100, '千': 10**3, '万': 10**4, '亿': 10**8,
              'thousand': 10**3, 'million': 10**6, 'billion': 10**9, 'trillion': 10**12}


def magnitude_factor(found):
    """The multiplier a MAGNITUDE match states; 1 without one."""
    if not found:
        return 1
    word = found[1].lower()
    return MAGNITUDES.get(word) or math.prod(MAGNITUDES[char] for char in word)


def unit_magnitude(unit):
    """The multiplier of a unit's numerator: "USD million" scales a value, "美元/百万英热单位" and "per 千" do not."""
    numerator = re.split(r'/|\bper\b|每', unicodedata.normalize('NFKC', unit or ''), maxsplit=1, flags=re.I)[0]
    return magnitude_factor(MAGNITUDE.search(numerator))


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
    fallback = unit_magnitude(unit)
    matches = list(AMOUNT.finditer(text))
    result = []
    for match in matches:
        magnitude = MAGNITUDE.match(text, match.end())
        # A unit field belongs to the atom's one value, never to unrelated years in the quote.
        factor = magnitude_factor(magnitude) if magnitude or len(matches) != 1 else fallback
        number = Decimal(normalize_number(match[0]))
        with localcontext() as context:
            context.prec = len(number.as_tuple().digits) + 13
            result.append(number * factor)
    return result


def without_cited_filenames(text, rows, evidence):
    """Exclude only a quoted filename uniquely identifying one of the cited sources."""
    labels = {}
    for row in evidence.values():
        label, source = row.get('report_label'), row.get('source')
        if isinstance(label, str) and isinstance(source, str) and source and PurePath(label).suffix:
            labels.setdefault(label, set()).add(source)
    cited = {(row.get('report_label'), row.get('source')) for row in rows}
    def remove(match):
        label = match[1]
        sources = labels.get(label, set())
        return ' ' if len(sources) == 1 and (label, next(iter(sources))) in cited else match[0]
    return re.sub(r'《([^《》]+)》', remove, text)


LOCATOR = re.compile(r'(?i)(?:表|图|\b(?:table|figure|fig\.))\s*\d+(?:\s*[-.]\s*\d+)*(?![\d.%％])')
PAGE_LOCATION = re.compile(r'(?i)(?:^|[/\s])page\s+(\d+)(?!\d)')
PAGE_MENTION = re.compile(r'(?i)(?:第\s*(\d+)\s*页|\b(?:page|p\.)\s*(\d+))(?![\d.%％])')


def cited_locator_filter(rows, evidence):
    """Identify only source filenames, anchored figure/table labels and recorded pages for cited sources."""
    sources = {row.get('source') for row in rows if row.get('source')}
    labels = {}
    for row in evidence.values():
        name, source = row.get('report_label'), row.get('source')
        if isinstance(name, str) and isinstance(source, str) and source and PurePath(name).suffix:
            labels.setdefault(name, set()).add(source)
    names = [unicodedata.normalize('NFKC', name) for name, origins in labels.items()
             if len(origins) == 1 and origins <= sources]
    tables, pages = set(), set()
    for row in evidence.values():
        if row.get('source') not in sources:
            continue
        original = [row.get('quote') or '', *(a.get('quote', '') for a in row.get('relation_anchors', ()))]
        for text in original:
            tables.update(re.sub(r'\s+', '', m[0]).casefold()
                          for m in LOCATOR.finditer(unicodedata.normalize('NFKC', text)))
        pages.update(m[1] for m in PAGE_LOCATION.finditer(str(row.get('location') or '')))

    def remove(text):
        text = unicodedata.normalize('NFKC', text or '')
        for name in names:
            text = re.sub(r'(?<![A-Za-z0-9_./\\-])' + re.escape(name) + r'(?![A-Za-z0-9_./\\-])', ' ', text)
        text = LOCATOR.sub(lambda m: ' ' if re.sub(r'\s+', '', m[0]).casefold() in tables else m[0], text)
        return PAGE_MENTION.sub(lambda m: ' ' if (m[1] or m[2]) in pages else m[0], text)
    return remove


def validate_claim_support(text, refs, evidence, label, *, calculations=(), tabular=None, source_locators=False):
    tabular = CELL_SEPARATOR in text if tabular is None else tabular
    rows = [evidence[eid] for eid in refs]
    strip_locators = cited_locator_filter(rows, evidence) if source_locators else lambda value: value
    # Verbatim context counts: table-row years live in the header anchor, a report's month in its release date.
    sources, supported = [], set()
    for row in rows:
        context = [strip_locators(source) for source in (row.get('quote'), row.get('reference_period'), row.get('report_title'),
                                                          *(a['quote'] for a in row.get('relation_anchors', ()))) if source]
        sources.extend(context)
        local = set().union(*map(printed_amounts, context))
        literal = strip_locators(str(row.get('value_literal') or row.get('value') or ''))
        raw, scaled = printed_amounts(literal), set(scaled_amounts(literal, row.get('unit')))
        # A sentence states the magnitude itself; a table cell's magnitude stands in its column header.
        if raw != scaled and not tabular:
            local -= raw
        elif tabular:
            # The bare digits too: "823.4万吨" fills a cell printed 823.4 under a 万吨 header.
            local |= raw | {Decimal(normalize_number(match[0]))
                            for match in AMOUNT.finditer(unicodedata.normalize('NFKC', literal))}
        supported |= local | scaled
        # "下降15%" is recorded as -15, so the signed form states the same value.
        if (value := str(row.get('value'))).startswith(('-', '−')):
            supported.update(scaled_amounts(value, row.get('unit')))
    supported |= {Decimal(part) for row in rows for part in re.findall(r'\d+', known(row.get('publication_date')) or '')}
    if calculations:
        from research_core.document.calculation import evaluate
        for formula in calculations:
            result, scale = evaluate(formula, refs, evidence)
            number = Decimal(result.rstrip('%'))
            supported.add(number * scale)
            if tabular:  # the column header states the magnitude
                supported.add(number)
    # An unsigned number may state a decline ("下降11%" for -11.0); the direction is the review's to judge.
    supported |= {-number for number in supported if number < 0}
    months = {MONTHS.index(name) + 1 for source in sources for name in MONTHS
              if re.search(rf'\b{name}\b', source)}
    numeric_text = strip_locators(without_cited_filenames(text, rows, evidence))
    unsupported = [number for number in scaled_amounts(numeric_text)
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
