"""Explicit, source-backed addition, subtraction and part-of-total share of two quantities."""
from decimal import Decimal, ROUND_HALF_UP, localcontext
import unicodedata

from research_core.common import fields, nonempty
from research_core.document.attribution import MAGNITUDE, magnitude_factor, unit_magnitude
from research_core.numbers import LITERAL_NUM, normalize_number
from research_core.document.syntax import require


def calculate(formula, refs, evidence):
    """The printed result of a calculation."""
    return evaluate(formula, refs, evidence)[0]


def evaluate(formula, refs, evidence):
    """Return (result, scale) of two cited, printed operands of the same unit.

    A sum or difference is exact; scale is the magnitude it is counted in: the unit's (万吨), or else the smaller
    one printed with the operands (亿). ``/`` is part over total, written as a percentage with 0-2 ``decimals``.
    """
    operator = formula.get('operator') if isinstance(formula, dict) else None
    ratio = operator == '/'
    fields(formula, ('operator', 'operands', *(('decimals',) if ratio else ())), label='calculation')
    require(operator in ('+', '-', '/'), 'calculation operator must be +, - or /')
    if ratio:
        require(type(formula['decimals']) is int and 0 <= formula['decimals'] <= 2, 'share decimals must be 0, 1 or 2')
    operands = formula['operands']
    require(isinstance(operands, list) and len(operands) == 2, 'calculation needs two operands')
    values, units, factors = [], [], []
    for operand in operands:
        fields(operand, ('evidence_id',), label='calculation operand')
        eid = operand['evidence_id']
        require(eid in refs and eid in evidence, 'calculation operand must be cited evidence')
        row = evidence[eid]
        literal = row.get('value_literal')
        require(nonempty(literal), 'calculation operand lacks a printed value')
        matches = list(LITERAL_NUM.finditer(literal))
        require(len(matches) == 1, 'calculation operand must contain exactly one number')
        number = matches[0][0]
        sources = [row.get('quote', ''), *(a.get('quote', '') for a in row.get('relation_anchors', ()))]
        printed = {Decimal(normalize_number(m[0])) for source in sources for m in LITERAL_NUM.finditer(source)}
        value = Decimal(normalize_number(number))
        require(value in printed, 'calculation operand is absent from cited evidence')
        unit = row.get('unit')
        require(nonempty(unit) and unit.strip().casefold() != 'unknown', 'calculation operand unit is missing')
        require('%' not in unit and '％' not in unit and '‰' not in unit and
                'percent' not in unit.casefold() and '百分' not in unit,
                'calculation operands must not be percentages or rates')
        values.append(value)
        units.append(unicodedata.normalize('NFKC', unit).strip().casefold())
        printed_magnitude = MAGNITUDE.match(literal, matches[0].end())
        factors.append(magnitude_factor(printed_magnitude) if printed_magnitude else unit_magnitude(unit))
    require(units[0] == units[1], 'calculation operand units differ')
    scale = unit_magnitude(units[0])
    if scale == 1:
        scale = min(factors)
    # Magnitudes are powers of ten: shifting the exponent keeps each operand's printed precision.
    values = [value.scaleb(len(str(factor)) - len(str(scale))) for value, factor in zip(values, factors)]
    if ratio:
        require(values[1] != 0, 'share total must not be zero')
        share = (values[0] * 100 / values[1]).quantize(Decimal(1).scaleb(-formula['decimals']), ROUND_HALF_UP)
        return format(share, 'f') + '%', 1
    precision = max(0, *(-value.as_tuple().exponent for value in values))
    with localcontext() as context:
        context.prec = max(value.adjusted() for value in values) + precision + 3
        result = values[0] + values[1] if operator == '+' else values[0] - values[1]
        return format(result, f'.{precision}f'), scale
