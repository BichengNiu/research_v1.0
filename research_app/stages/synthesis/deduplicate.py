"""Conservative numeric duplicate candidates before semantic review."""
import re
import unicodedata

from research_core import document
from research_core.document.calculation import calculate
from research_core.document.attribution import AMOUNT, MAGNITUDE, scaled_amounts
from research_app.stages.synthesis import patch


def normalized(text):
    return re.sub(r'[^\w]+', '', unicodedata.normalize('NFKC', text))


def known(value):
    return value is not None and str(value).strip().casefold() not in ('', 'unknown')


def registered(row, number):
    literal = row.get('value_literal') if known(row.get('value_literal')) else row.get('value')
    if not known(literal) or scaled_amounts(str(literal), row.get('unit')) != [number]:
        return False
    quote = unicodedata.normalize('NFKC', row.get('quote') or '')
    occurrences = []
    for match in AMOUNT.finditer(quote):
        magnitude = MAGNITUDE.match(quote, match.end())
        token = quote[match.start():magnitude.end() if magnitude else match.end()]
        occurrences.extend(scaled_amounts(token, row.get('unit')))
    return occurrences.count(number) == 1


def equivalent(first, second, evidence, number):
    fields = ('indicator', 'reference_period', 'geography', 'unit', 'original_institution', 'basis', 'qualifier')
    for a in first['evidence_ids']:
        for b in second['evidence_ids']:
            x, y = evidence[a], evidence[b]
            if not (registered(x, number) and registered(y, number)):
                continue
            if a == b:
                return True
            position = ('source', 'chunk_id', 'value_start')
            if all(known(x.get(k)) and x.get(k) == y.get(k) for k in position):
                return True
            if all(known(x.get(k)) and x.get(k) == y.get(k) for k in fields):
                return True
    return False


def candidates(drafts, evidence):
    """Return safe deletion proposals and uncertain pairs, with original zero-based locations."""
    entries = []
    for section, draft in drafts.items():
        for block_index, block in enumerate(draft['blocks']):
            for ordinal, (group, position) in enumerate(patch.claim_slots(block) or ()):
                claim = group[position]
                if 'cells' in claim:
                    text = ' '.join(calculate(cell['calculation'], claim['evidence_ids'], evidence)
                                    if isinstance(cell, dict) else cell for cell in claim['cells'])
                else:
                    text = claim['text']
                    for i, formula in enumerate(claim.get('calculations', [])):
                        text = text.replace('{calc:' + str(i) + '}', calculate(formula, claim['evidence_ids'], evidence))
                numbers = set(scaled_amounts(text))
                if numbers:
                    entries.append(dict(place=(section, block_index, ordinal), block=block, claim=claim,
                                        text=text, numbers=numbers, table=block['kind'] == 'table'))
    proposals, unsure, removed, reported = [], [], set(), set()
    for index, current in enumerate(entries):
        if current['place'] in removed:
            continue
        for later in entries[index + 1:]:
            if later['place'] in removed or not current['numbers'] & later['numbers']:
                continue
            shared = current['numbers'] & later['numbers']
            if not all(equivalent(current['claim'], later['claim'], evidence, number) for number in shared):
                if later['place'] not in reported:
                    unsure.append((later['place'], current['place'], later['text'],
                                   '数值相同但不能确认不同证据是同一事实'))
                    reported.add(later['place'])
                continue
            # A table wins over prose regardless of their order; otherwise keep the earlier item.
            target, kept = (current, later) if later['table'] and not current['table'] else (later, current)
            if target['table'] and not kept['table']:
                continue
            same_numbers = (target['numbers'] <= kept['numbers'] and all(
                equivalent(target['claim'], kept['claim'], evidence, number) for number in target['numbers']))
            same_text = normalized(target['text']) == normalized(kept['text'])
            same_note = target['claim'].get('note') == kept['claim'].get('note')
            if target['table']:
                same_text = (target['place'][:2] != kept['place'][:2] and kept['table']
                             and patch.columns(target['block'], target['claim']) == patch.columns(kept['block'], kept['claim']))
            elif not kept['table']:
                same_text = True
            if same_numbers and same_text and same_note:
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
