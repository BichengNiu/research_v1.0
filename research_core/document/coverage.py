"""Document coverage: evidence coverage, omissions and disclosures of a structured draft."""
from research_core.common import fields, nonempty, unit_doubt, unit_notice
from research_core.document.syntax import DUPLICATE_PREFIX, OMISSION_PREFIX, UNIT_PREFIX, require, strings
from research_core.document.compose import compile_body, render_abstract
from research_core.document.review import REVIEW_PREFIX, reconcile_review


# Retrieve taxonomy-1 primary type; a selected direct forecast answers the research question itself.
FORECAST_TYPE = '预测/估计数据'


def required_importance(row):
    """Program floor for importance, derived from the frozen selection and extraction classification."""
    return row.get('relevance') == 'direct' and row.get('information_type') == FORECAST_TYPE


def omission_notice(row, reason, zh):
    return OMISSION_PREFIX[zh] + row['summary'] + ('（' if zh else ' (') + reason + ('）' if zh else ')')



def covered_evidence(units, evidence):
    """An evidence item is covered when an accepted unit explicitly cites its ID."""
    return {eid for unit in units for eid in unit['evidence_ids'] if eid in evidence}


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
    covered.update(eid for note in candidate.get('notes', ()) for eid in note.get('evidence_ids', ()))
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
    covered.update(eid for note in body['notes'] for eid in note.get('evidence_ids', ()))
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
