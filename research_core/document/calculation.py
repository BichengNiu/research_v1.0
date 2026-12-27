"""Explicit, source-backed addition and subtraction of two quantities."""
from decimal import Decimal, localcontext
import unicodedata

from research_core.common import fields, nonempty
from research_core.numbers import LITERAL_NUM, normalize_number
from research_core.document.syntax import require


def calculate(formula, refs, evidence):
    """Return an exact decimal result from two cited, printed operands of the same unit."""
    fields(formula, ('operator', 'operands'), label='calculation')
    require(formula['operator'] in ('+', '-'), 'calculation operator must be + or -')
    operands = formula['operands']
    require(isinstance(operands, list) and len(operands) == 2, 'calculation needs two operands')
    values, units = [], []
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
                'ratio calculations are not supported')
        values.append(value)
        units.append(unicodedata.normalize('NFKC', unit).strip().casefold())
    require(units[0] == units[1], 'calculation operand units differ')
    precision = max(0, *(-value.as_tuple().exponent for value in values))
    with localcontext() as context:
        context.prec = max(value.adjusted() for value in values) + precision + 3
        result = values[0] + values[1] if formula['operator'] == '+' else values[0] - values[1]
        return format(result, f'.{precision}f')
