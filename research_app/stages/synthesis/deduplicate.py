"""Numeric duplicates: pair equal numbers and record the model's judgments for review."""
import json
import re
import unicodedata

from research_app import calls, host
from research_app.stages.synthesis import contracts as synthesis_contracts_mod, draft as draft_mod, patch
from research_core import common
from research_core.document.attribution import MAGNITUDE, scaled_amounts

VERDICTS = ('redundant', 'partial', 'analysis', 'different', 'uncertain')
PERCENT = re.compile(r'%|per ?cent(?:age)?|百分比?')
EVIDENCE_FIELDS = ('source', 'report_label', 'report_title', 'location', 'summary', 'quote',
                   'relation_anchors', 'reference_period', 'publication_date', 'original_institution',
                   'value_literal', 'unit')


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
                if 'cells' in sentence:
                    headers = block['headers']
                    cells = patch.rendered(sentence, evidence)
                    def stated_unit(text):
                        text = unicodedata.normalize('NFKC', str(text))
                        parenthesized = re.search(r'\(([^()]*)\)', text)
                        return parenthesized[1] if parenthesized else text.rsplit('/', 1)[-1] if '/' in text else None
                    shared = stated_unit(headers[0]) if headers else None
                    row_unit = stated_unit(cells[0]) if cells else None
                    numbers = set()
                    for cell, header in zip(cells, headers):
                        unit = stated_unit(header)
                        if unit is None:
                            unit = row_unit if row_unit is not None else shared
                        if (re.search(r'\d\s*[A-Za-z\u4e00-\u9fff%％]', str(cell))
                                or (unit and PERCENT.search(unit))):
                            unit = None
                        numbers.update(patch.quantities(str(cell), unit))
                else:
                    numbers = patch.printed(block, sentence, evidence)
                if not numbers:
                    continue
                cells = patch.rendered(sentence, evidence)
                row = 'cells' in sentence
                text = ('；'.join(f'{header}：{cell}' for header, cell in zip(block['headers'], cells))
                        if row else cells[0])
                found.append(dict(place=(section, number, claim), title=titles[section], row=row, text=text,
                                  numbers=numbers, evidence_ids=sentence['evidence_ids'],
                                  note=sentence.get('note'), block_note=block.get('note')))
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


def evidence_view(row):
    """Source context needed to identify a cited fact, without unrelated extraction metadata."""
    return {key: row[key] for key in EVIDENCE_FIELDS if row.get(key) is not None}


def request(found, pairs, evidence):
    """Each unit once, linked to only its cited source evidence."""
    shown = sorted({index for pair in pairs for index in pair})
    cited = {eid for index in shown for eid in found[index]['evidence_ids']}
    return dict(units=[dict(id=f'U{index}', section=found[index]['title'], place=found[index]['place'],
                            kind='表格行' if found[index]['row'] else '正文句', text=found[index]['text'],
                            evidence_ids=found[index]['evidence_ids'], note=found[index]['note'],
                            block_note=found[index]['block_note'])
                       for index in shown],
                pairs=[dict(pair=number, a=f'U{a}', b=f'U{b}') for number, (a, b) in enumerate(pairs, 1)],
                evidence={eid: evidence_view(evidence[eid]) for eid in sorted(cited)})


def request_size(prompt, payload):
    """Reserve output space as well as the complete uncompressed request."""
    return (len(prompt.encode('utf-8')) + len(json.dumps(payload, ensure_ascii=False).encode('utf-8'))
            + 4096 + 80 * len(payload['pairs']))


def batches(found, pairs, evidence, prompt):
    """Split the pairs only when one request would exceed the input or output capacity."""
    batch = []
    for pair in pairs:
        if batch and (len(batch) == synthesis_contracts_mod.DUPLICATE_PAIRS_PER_CALL
                      or request_size(prompt, request(found, [*batch, pair], evidence))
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
    given = {}
    for row in rows:
        pair, verdict = row['pair'], row['verdict']
        given[pair] = verdict if given.get(pair, verdict) == verdict else 'uncertain'
    return [[pair, verdict] for pair, verdict in given.items()]


def judge(ctx, found, pairs, *, prompt=None):
    """The model's verdict for each pair, None where it gave none. Transport and quota errors pause the run."""
    prompt, verdicts = prompt or synthesis_contracts_mod.DUPLICATE_PROMPT, []
    for batch in batches(found, pairs, ctx.evidence, prompt):
        payload = request(found, batch, ctx.evidence)
        if request_size(prompt, payload) > synthesis_contracts_mod.SYNTHESIS_INPUT_BYTES:
            verdicts.extend(['oversized'] * len(batch))
            continue
        identity = common.key([prompt, payload, getattr(ctx.generate, 'execution_identity', None)])

        def compute():
            try:
                _, rows = calls.checked_call(
                    ctx.generate, prompt, payload, lambda response: read_verdicts(response, len(batch)),
                    attempts=3, error_prefix='删重判断校验失败：', complete=lambda rows: len(rows) == len(batch),
                    reject=lambda response, exc: draft_mod.save_rejected(ctx.root, 'duplicate', response, exc))
            except (host.ModelTransportError, host.OutputTruncated):
                raise
            except ValueError:
                rows = []  # every pair stays and is recorded as uncertain
            # Only a complete judgement is saved; a failed or partial one is asked again on the next run.
            return (dict(identity=identity, verdicts=rows) if len(rows) == len(batch) else None), rows

        rows = calls.cached(ctx.root / f'duplicate-{identity[:16]}.json', compute,
                            read=lambda record: record['verdicts'], reused=ctx.generate)
        given = dict(rows)
        verdicts += [given.get(number) for number in range(1, len(batch) + 1)]
    return verdicts


def deduplicate(ctx, drafts, titles, judged):
    """Record each suspected or uncertain pair, without changing {section: draft}.

    ``judged`` maps both units' locations, titles, text and evidence context to their verdict, so a later pass asks
    again when any of those inputs change.
    """
    found = numbered_units(drafts, titles, ctx.evidence)
    pairs = candidates(found, ctx.evidence)
    keys = [common.key([synthesis_contracts_mod.DUPLICATE_PROMPT,
                        found[a]['place'], found[a]['title'], found[a]['text'], found[a]['evidence_ids'],
                        found[a]['note'], found[a]['block_note'], found[b]['place'], found[b]['title'],
                        found[b]['text'], found[b]['evidence_ids'], found[b]['note'], found[b]['block_note'],
                        {eid: evidence_view(ctx.evidence[eid]) for eid in
                         sorted(set(found[a]['evidence_ids']) | set(found[b]['evidence_ids']))}])
            for a, b in pairs]
    new = {key: pair for key, pair in zip(keys, pairs) if key not in judged}
    judged.update(zip(new, judge(ctx, found, list(new.values()))))
    notices = []
    for (a, b), key in zip(pairs, keys):
        verdict = judged[key]
        if verdict in ('redundant', 'partial', 'uncertain', 'oversized', None):
            shared = sorted({abs(n) for n in found[a]['numbers']} & {abs(n) for n in found[b]['numbers']})
            notices.append(dict(first=found[a], second=found[b], numbers=[format(n, 'f') for n in shared],
                                verdict=verdict))
    return notices
