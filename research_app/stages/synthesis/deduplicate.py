"""Numeric duplicates: the program pairs equal numbers, the model judges each pair, the program deletes."""
from collections import defaultdict
import json
import re
import unicodedata

from research_app import calls, host
from research_app.stages.synthesis import contracts as synthesis_contracts_mod, draft as draft_mod, patch
from research_core import common
from research_core.document.attribution import MAGNITUDE, scaled_amounts

VERDICTS = ('redundant', 'analysis', 'different', 'uncertain')
PLACE = ('section', 'block', 'claim')
PERCENT = re.compile(r'%|per ?cent(?:age)?|百分比?')


def base_unit(row):
    """The evidence unit without its magnitude, '' when unrecorded; every spelling of percent is one unit."""
    unit = MAGNITUDE.sub('', unicodedata.normalize('NFKC', str(row.get('unit') or ''))).strip().casefold()
    return '' if unit == 'unknown' else '%' if PERCENT.fullmatch(unit) else unit


def holds(row, number):
    literal = str(row.get('value_literal') or row.get('value') or '')
    return [abs(value) for value in scaled_amounts(literal, row.get('unit'))] == [abs(number)]


def comparable(first, second, evidence, number):
    """Sentences writing one number are compared unless their evidence records it in two different units."""
    if set(first['evidence_ids']) & set(second['evidence_ids']):
        return True
    units = [{base_unit(evidence[eid]) for eid in unit['evidence_ids'] if holds(evidence[eid], number)}
             for unit in (first, second)]
    return not all(units) or '' in units[0] | units[1] or bool(units[0] & units[1])


def numbered_units(drafts, titles, evidence):
    """Every sentence and table row that prints a quantity, in reading order."""
    found = []
    for section, draft in sorted(drafts.items()):
        for number, block in enumerate(draft['blocks']):
            for claim, (group, position) in enumerate(patch.claim_slots(block) or ()):
                sentence = group[position]
                if not (numbers := patch.printed(block, sentence, evidence)):
                    continue
                cells = patch.rendered(sentence, evidence)
                row = 'cells' in sentence
                text = ('；'.join(f'{header}：{cell}' for header, cell in zip(block['headers'], cells))
                        if row else cells[0])
                found.append(dict(place=(section, number, claim), title=titles[section], row=row, text=text,
                                  numbers=numbers, evidence_ids=sentence['evidence_ids']))
    return found


def candidates(found, evidence):
    """Index pairs of units printing an equal quantity whose units can match; identical rows always pair."""
    pairs = []
    for first, a in enumerate(found):
        for second in range(first + 1, len(found)):
            b = found[second]
            sizes = {abs(number) for number in b['numbers']}
            if (a['row'] and b['row'] and a['numbers'] == b['numbers']
                    or any(abs(number) in sizes and comparable(a, b, evidence, number) for number in a['numbers'])):
                pairs.append((first, second))
    return pairs


def request(found, pairs):
    """The judging payload of some pairs: each unit once, then the pairs naming them."""
    shown = sorted({index for pair in pairs for index in pair})
    return dict(units=[dict(id=f'U{index}', section=found[index]['title'],
                            kind='表格行' if found[index]['row'] else '正文句', text=found[index]['text'])
                       for index in shown],
                pairs=[dict(pair=number, a=f'U{a}', b=f'U{b}') for number, (a, b) in enumerate(pairs, 1)])


def batches(found, pairs):
    """Split the pairs only when one request would exceed the input or output capacity."""
    batch = []
    for pair in pairs:
        if batch and (len(batch) == synthesis_contracts_mod.DUPLICATE_PAIRS_PER_CALL
                      or len(json.dumps(request(found, [*batch, pair]), ensure_ascii=False).encode('utf-8'))
                      > synthesis_contracts_mod.SYNTHESIS_INPUT_BYTES):
            yield batch
            batch = []
        batch.append(pair)
    if batch:
        yield batch


def read_verdicts(response, count):
    common.fields(response, ('verdicts',), label='duplicate judgement')
    rows = common.sequence(response['verdicts'], 'verdicts')
    if any(not isinstance(row, dict) or row.get('pair') not in range(1, count + 1)
           or row.get('verdict') not in VERDICTS for row in rows):
        raise ValueError('each verdict must be {pair, verdict} with a supplied pair number and a listed verdict')
    if any(row['verdict'] == 'redundant' and ('replacement' not in row or
           row['replacement'] is not None and not isinstance(row['replacement'], str)) for row in rows):
        raise ValueError('redundant verdicts require replacement (text or null)')
    return [[row['pair'], [row['verdict'], row.get('replacement')]] for row in rows]


def judge(ctx, found, pairs):
    """The model's verdict for each pair, None where it gave none. Transport and quota errors pause the run."""
    prompt, verdicts = synthesis_contracts_mod.DUPLICATE_PROMPT, []
    for batch in batches(found, pairs):
        payload = request(found, batch)
        identity = common.key([prompt, payload])

        def compute():
            try:
                _, rows = calls.checked_call(
                    ctx.generate, prompt, payload, lambda response: read_verdicts(response, len(batch)),
                    attempts=3, error_prefix='删重判断校验失败：',
                    reject=lambda response, exc: draft_mod.save_rejected(ctx.root, 'duplicate', response, exc))
            except (host.ModelTransportError, host.OutputTruncated):
                raise
            except ValueError:
                rows = []  # every pair stays and is recorded as uncertain
            return dict(identity=identity, verdicts=rows), rows

        rows = calls.cached(ctx.root / f'duplicate-{identity[:16]}.json', compute,
                            read=lambda record: record['verdicts'], reused=ctx.generate)
        given = dict(rows)
        verdicts += [given.get(number) for number in range(1, len(batch) + 1)]
    return verdicts


def deduplicate(ctx, drafts, titles, judged):
    """Deletion proposals and unanswered pairs of {section: draft}.

    ``judged`` maps the two texts of a pair to its verdict and is extended in place, so a later pass asks only about
    sentences that changed.
    """
    found = numbered_units(drafts, titles, ctx.evidence)
    pairs = candidates(found, ctx.evidence)
    keys = [(found[a]['text'], found[b]['text']) for a, b in pairs]
    new = {key: pair for key, pair in zip(keys, pairs) if key not in judged}
    judged.update(zip(new, judge(ctx, found, list(new.values()))))
    partners, targets, unanswered = defaultdict(list), defaultdict(list), []
    for (a, b), key in zip(pairs, keys):
        if judged[key] is None:
            unanswered.append((found[b]['place'], found[a]['place'], found[b]['text'], 'AI 未返回判断'))
        elif judged[key][0] == 'uncertain':
            unanswered.append((found[b]['place'], found[a]['place'], found[b]['text'], 'AI 无法确定'))
        elif judged[key][0] != 'different':
            # Either verdict names one fact, so either unit keeps its numbers; only a redundant pair removes one.
            partners[a].append(b)
            partners[b].append(a)
            if judged[key][0] == 'redundant':
                # Text repeating a table goes; between two texts or two rows the later one goes.
                targets[a if found[b]['row'] and not found[a]['row'] else b].append(judged[key][1])

    def location(index):
        return dict(zip(PLACE, found[index]['place']))

    # Sentences go before rows, so a row is only dropped against what still stands.
    deletions = []
    for target in sorted(targets, key=lambda index: (found[index]['row'], -index)):
        choices = targets[target]
        if any(choice != choices[0] for choice in choices) or (found[target]['row'] and choices[0] is not None):
            unanswered.append((found[target]['place'], found[partners[target][0]]['place'],
                               found[target]['text'], 'AI 的改写方案冲突或不适用于表格行'))
            continue
        deletions.append(dict(location(target), keeps=[location(index) for index in sorted(partners[target])
                                                       if index not in targets], replacement=choices[0]))
    return deletions, unanswered
