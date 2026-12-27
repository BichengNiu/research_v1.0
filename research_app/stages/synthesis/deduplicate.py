"""Conservative numeric duplicate candidates before semantic review."""
import re
import unicodedata

from research_core.document.calculation import calculate
from research_core.document.syntax import CELL_SEPARATOR
from research_core.document.attribution import AMOUNT, MAGNITUDE, scaled_amounts
from research_core.validate import numeric_spans
from research_app.stages.synthesis import patch

CLAUSES = re.compile(r'(?<!\d),|,(?!\d)|[，；;。]')


def normalized(text):
    return re.sub(r'[^\w]+', '', unicodedata.normalize('NFKC', text))


def known(value):
    return value is not None and str(value).strip().casefold() not in ('', 'unknown')


def quantities(text):
    """The scaled quantities a sentence states; dates, years and other labels are not facts."""
    values = set()
    for start, end, _ in numeric_spans(dict(text=text, kind='paragraph')):
        magnitude = MAGNITUDE.match(text, end)
        values.update(scaled_amounts(text[start:magnitude.end() if magnitude else end]))
    return values


def holds(row, number):
    literal = row.get('value_literal') if known(row.get('value_literal')) else row.get('value')
    return known(literal) and scaled_amounts(str(literal), row.get('unit')) == [number]


def registered(row, number):
    """The evidence's own value, printed only once in its quote, so a sentence writing it states that fact."""
    if not holds(row, number):
        return False
    quote = unicodedata.normalize('NFKC', row.get('quote') or '')
    occurrences = []
    for match in AMOUNT.finditer(quote):
        magnitude = MAGNITUDE.match(quote, match.end())
        token = quote[match.start():magnitude.end() if magnitude else match.end()]
        occurrences.extend(scaled_amounts(token, row.get('unit')))
    return occurrences.count(number) == 1


def base_unit(row):
    unit = row.get('unit')
    return MAGNITUDE.sub('', unicodedata.normalize('NFKC', unit)).strip().casefold() if known(unit) else ''


def comparable(first, second, evidence, number):
    """Sentences writing one number are compared unless their evidence records it in two different units."""
    if set(first['evidence_ids']) & set(second['evidence_ids']):
        return True
    units = [{base_unit(evidence[eid]) for eid in claim['evidence_ids'] if holds(evidence[eid], number)}
             for claim in (first, second)]
    return not all(units) or '' in units[0] | units[1] or bool(units[0] & units[1])


def same_fact(a, b, evidence, number):
    """Whether evidence a and b record one fact with this value."""
    x, y = evidence[a], evidence[b]
    if not (registered(x, number) and registered(y, number)):
        return False
    position = ('source', 'chunk_id', 'value_start')
    fields = ('indicator', 'reference_period', 'geography', 'unit', 'original_institution', 'basis', 'qualifier')
    return a == b or any(all(known(x.get(k)) and x.get(k) == y.get(k) for k in group)
                         for group in (position, fields))


def matches(target, kept, evidence, number):
    """The target's evidence whose fact with this number the kept sentence cites."""
    return {a for a in target['evidence_ids']
            if any(same_fact(a, b, evidence, number) for b in kept['evidence_ids'])}


def restated(target, kept, evidence):
    """Every quantity and every cited evidence of the target stands in the kept sentence as the same fact."""
    found = [matches(target['claim'], kept['claim'], evidence, number) for number in target['facts']]
    return all(found) and set().union(*found) == set(target['claim']['evidence_ids'])


def adds_nothing(target, kept):
    """A sentence repeated in other words has no clause without a quantity, which would state something more."""
    return (normalized(target) in normalized(kept)
            or all(quantities(clause) for clause in CLAUSES.split(target) if normalized(clause)))


def candidates(drafts, evidence):
    """Return safe deletion proposals and uncertain pairs, with original zero-based locations."""
    entries = []
    for section, draft in drafts.items():
        for block_index, block in enumerate(draft['blocks']):
            for ordinal, (group, position) in enumerate(patch.claim_slots(block) or ()):
                claim = group[position]
                if 'cells' in claim:
                    text = CELL_SEPARATOR.join(calculate(cell['calculation'], claim['evidence_ids'], evidence)
                                    if isinstance(cell, dict) else cell for cell in claim['cells'])
                else:
                    text = claim['text']
                    for i, formula in enumerate(claim.get('calculations', [])):
                        text = text.replace('{calc:' + str(i) + '}', calculate(formula, claim['evidence_ids'], evidence))
                if facts := quantities(text):
                    headers = block['headers'] if 'cells' in claim else []
                    entries.append(dict(place=(section, block_index, ordinal), block=block, claim=claim,
                                        text=text, facts=facts, table=block['kind'] == 'table',
                                        numbers=set(scaled_amounts(text)),
                                        stated=set(scaled_amounts(CELL_SEPARATOR.join([*headers, text])))))
    proposals, unsure, removed, reported = [], [], set(), set()
    for index, current in enumerate(entries):
        if current['place'] in removed:
            continue
        for later in entries[index + 1:]:
            if later['place'] in removed:
                continue
            shared = [number for number in current['facts'] & later['facts']
                      if comparable(current['claim'], later['claim'], evidence, number)]
            if not shared:
                continue
            if not all(matches(current['claim'], later['claim'], evidence, number) for number in shared):
                if later['place'] not in reported:
                    unsure.append((later['place'], current['place'], later['text'],
                                   '数值相同但不能确认不同证据是同一事实'))
                    reported.add(later['place'])
                continue
            # A table wins over prose regardless of their order; otherwise keep the earlier item.
            target, kept = (current, later) if later['table'] and not current['table'] else (later, current)
            complete = (target['facts'] <= kept['facts'] and target['numbers'] <= kept['stated']
                        and restated(target, kept, evidence))
            if target['table']:
                restates = (target['place'][:2] != kept['place'][:2] and kept['table']
                            and patch.columns(target['block'], target['claim'])
                            == patch.columns(kept['block'], kept['claim']))
            elif kept['table']:
                restates = normalized(target['text']) == normalized(kept['text'])
            else:
                restates = adds_nothing(target['text'], kept['text'])
            if complete and restates and target['claim'].get('note') == kept['claim'].get('note'):
                section, block, claim = target['place']
                keep_section, keep_block, keep_claim = kept['place']
                proposals.append(dict(section=section, block=block, claim=claim,
                                      keep=dict(section=keep_section, block=keep_block, claim=keep_claim)))
                removed.add(target['place'])
                if target is current:
                    break
            elif target['place'] not in reported:
                unsure.append((target['place'], kept['place'], target['text'],
                               '数值或措辞含额外信息，无法机械确认重复及其分析作用'))
                reported.add(target['place'])
    return proposals, unsure
