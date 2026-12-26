"""Document coverage: evidence coverage, omissions and disclosures of a structured draft."""
import re
import unicodedata

from research_core.common import fields, nonempty, unit_doubt, unit_notice
from research_core.document.syntax import DUPLICATE_PREFIX, OMISSION_PREFIX, UNIT_PREFIX, require, strings
from research_core.document.values import PERIOD, fact_text, known, stated_values
from research_core.document.attribution import amount_tokens, names_institution
from research_core.document.compose import compile_body, render_abstract
from research_core.document.review import REVIEW_PREFIX, reconcile_review


# Retrieve taxonomy-1 primary type; a selected direct forecast answers the research question itself.
FORECAST_TYPE = '预测/估计数据'


def required_importance(row):
    """Program floor for importance, derived from the frozen selection and extraction classification."""
    return row.get('relevance') == 'direct' and row.get('information_type') == FORECAST_TYPE


def omission_notice(row, reason, zh):
    return OMISSION_PREFIX[zh] + row['summary'] + ('（' if zh else ' (') + reason + ('）' if zh else ')')


def fact_key(row, statement=''):
    """Identify a quantitative fact while preserving geography, unit, direction and period qualifiers."""
    agency, indicator = (fact_text(row.get(key)) for key in ('original_institution', 'indicator'))
    literal = row.get('value_literal') or ''
    numbers = amount_tokens(literal)
    if not (agency and indicator and numbers):
        return None
    period = re.sub(r'(\d{4})年(?=年底|年初|$)', r'\1', known(row.get('reference_period')) or '')
    if annual := re.fullmatch(r'(\d{4})(?:年?全年|[eEfF])?', period):
        period = annual[1]
    if period == '全年' and statement:
        # A year's lead-in can govern several comma-separated indicators in the same sentence.
        matches = stated_values(statement, row)
        years = set()
        for match in matches:
            lead = re.split(r'[。！？；;]', statement[:match.start()])[-1]
            explicit = [value['year'] for value in PERIOD.finditer(lead) if value['year']]
            if explicit:
                years.add(explicit[-1])
        if len(years) == 1:
            period = years.pop()
    if not period:
        return None
    unit = unicodedata.normalize('NFKC', known(row.get('unit')) or
                                ('%' if '%' in literal or '%' in row.get('summary', '') else ''))
    # Retrieval records a verb-governed sign separately from the verbatim literal (e.g. 收缩3.9% → down).
    signed = tuple(-abs(n) if row.get('value_direction') == 'down' else n for n in numbers)
    # A recorded statistical basis (year over year vs quarter over quarter) or bound qualifier (超过3% vs 低于3%)
    # separates otherwise equal figures.
    return (agency, indicator, fact_text(period), fact_text(row.get('geography')), unit, signed,
            fact_text(row.get('basis')), fact_text(row.get('qualifier')))


def covered_evidence(units, evidence):
    """Resolve equivalent cited facts without changing which source positions were actually cited."""
    used = {eid for unit in units for eid in unit['evidence_ids']}
    keys = set()
    contexts = {}
    for unit in units:
        statement = unit['statement']
        institutions = {name for eid in unit['evidence_ids']
                        if (name := known(evidence[eid].get('original_institution')))}
        for eid in unit['evidence_ids']:
            row = evidence[eid]
            if key := fact_key(row, statement):
                keys.add(key)
        for name in institutions:
            passages = re.split(r'[。！？；;]', statement) if len(institutions) > 1 else [statement]
            contexts.setdefault(fact_text(name), []).extend(
                fact_text(passage) for passage in passages
                if len(institutions) == 1 or names_institution(passage, name))
    for eid, row in evidence.items():
        if eid in used:
            continue
        if (key := fact_key(row)) and (key in keys or (
                not key[3] and any(k[:3] == key[:3] and k[4:] == key[4:] for k in keys))):
            used.add(eid)
        elif not row.get('value_literal'):
            agency = fact_text(row.get('original_institution'))
            terms = [fact_text(term) for term in row.get('subjects', []) if len(fact_text(term)) >= 4]
            summary = fact_text(row.get('summary'))
            if agency and any(
                (summary and summary in passage) or
                (len(terms) >= 3 and len(summary) >= 12 and summary[-4:] in passage
                 and sum(term in passage for term in terms) >= len(terms) - 1)
                for passage in contexts.get(agency, ())
            ):
                used.add(eid)
    return used


def disclosed_limitations(limitations, dispositions, evidence, zh, covered):
    """Replace every program notice: doubted units, and omitted important facts the body does not cover."""
    kept = [text for text in limitations if not text.startswith((OMISSION_PREFIX[zh], UNIT_PREFIX[zh]))]
    units = [UNIT_PREFIX[zh] + unit_notice(row, zh) for row in evidence.values() if unit_doubt(row)]
    notices = [omission_notice(evidence[eid], d['reason'], zh) for eid, d in dispositions.items()
               if d['status'] == 'omitted' and d['important'] and eid not in covered
               and not d['reason'].startswith(DUPLICATE_PREFIX[zh])]
    return list(dict.fromkeys([*units, *kept, *notices]))


def current_disclosures(limitations, candidate, evidence, zh):
    """(limitations, review) of a candidate measured against its own body units, as validation computes them."""
    covered = covered_evidence(candidate['units'], evidence)
    limitations, review = reconcile_review(limitations, candidate['review'], covered, evidence)
    return disclosed_limitations(limitations, candidate['dispositions'], evidence, zh, covered), review


def complete_draft(draft, evidence, task, review, body, markdown, used):
    fields(draft, ('title','blocks','abstract','important_evidence','omissions','limitations'),
           ('duplicate_evidence',), label='draft')
    important = set(strings(draft['important_evidence'],'important evidence',allow_empty=True))
    require(important <= evidence.keys(), 'unknown important evidence')
    important |= {eid for eid, row in evidence.items() if required_importance(row)}
    omissions = draft['omissions']
    require(isinstance(omissions,dict) and omissions.keys() <= evidence.keys(),
            'invalid or unknown omission evidence ID')
    missing = sorted(set(evidence)-set(used)-{eid for eid, reason in omissions.items() if nonempty(reason)})
    require(not missing, 'omissions must explain every unused evidence ID: ' + ', '.join(missing))
    dispositions = {eid: dict(status='included',important=eid in important)
                    if eid in used else dict(status='omitted',important=eid in important,reason=omissions[eid])
                    for eid in evidence}
    zh = task['language'].lower().startswith('zh')
    abstract = render_abstract(draft['abstract'], evidence, zh, body['units'], body['paragraphs'], markdown)
    covered = covered_evidence(body['units'], evidence)
    # The review page reads findings from limitations; a finding missing there would vanish silently.
    recorded = {text.removeprefix(REVIEW_PREFIX) for text in strings(draft['limitations'], 'limitations', allow_empty=True)
                if text.startswith(REVIEW_PREFIX)}
    undisclosed = [text for text in strings(review['unresolved'], 'unresolved', allow_empty=True) if text not in recorded]
    require(not undisclosed, 'unresolved semantic review must be disclosed in limitations: ' + '; '.join(undisclosed))
    limitations, review = reconcile_review(draft['limitations'], review, covered, evidence)
    candidate = dict(abstract=abstract, **body, dispositions=dispositions,
                     limitations=disclosed_limitations(limitations, dispositions, evidence, zh, covered),
                     review=review, references=[])
    return candidate, markdown


def compile_draft(draft, evidence, task, review, *, max_heading_level=4):
    return complete_draft(draft, evidence, task, review,
                          *compile_body(draft, evidence, task, max_heading_level=max_heading_level))
