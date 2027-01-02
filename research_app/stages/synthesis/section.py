"""Mechanical section evidence permissions and revision acceptance.

Three borrow ranges, intentionally different: the section's sources (source_necessary_evidence),
a located block's sources (located_block_evidence) and an original sentence's cited sources (original_cited_sources).
"""
from research_app.stages.synthesis import context as context_mod, draft as draft_mod


def necessary(row):
    return (row.get('relevance') == 'necessary_context'
            or row.get('relevance') == 'direct' and row.get('value') is None)


def revalidated(ctx, draft, section, *, title, review=False):
    part = section['draft']
    subset = {eid: ctx.evidence[eid] for eid in section['candidate']['dispositions']}
    permitted = source_necessary_evidence(ctx.evidence, subset)
    cited = {eid for block in draft['blocks'] for eid in draft_mod.block_evidence(block)}
    foreign = cited - subset.keys()
    if foreign - permitted.keys():
        if review:
            return None
        raise ValueError('分节修订引用超出同源必要证据')
    subset.update({eid: permitted[eid] for eid in foreign})
    candidate, markdown, normalized, _, _ = draft_mod.validate_draft(
        draft, subset, ctx.task, ctx.books, section_title=title,
        retained=context_mod.retained_evidence(section['candidate']), importance=part.get('important_evidence'),
        limitations=part.get('limitations', []), allow_open_omissions=True)
    return dict(candidate=candidate, markdown=markdown, draft=normalized,
                borrowed_evidence=sorted(set(section.get('borrowed_evidence', ())) | foreign))


def source_necessary_context(evidence, subset):
    """Same-source context and non-data statements filed under other sections: distinct original text, not citable."""
    sources = {row['source'] for row in subset.values()}
    held = {(row['source'], row['location'], row['quote']) for row in subset.values()}
    rows = {}
    for eid, row in evidence.items():
        place = row['source'], row['location'], row['quote']
        if (eid not in subset and row['source'] in sources and place not in held
                and necessary(row)):
            rows.setdefault(place, {key: row[key] for key in ('source', 'report_label', 'location', 'quote')
                                    if key in row})
    return list(rows.values())


def source_necessary_evidence(evidence, subset):
    """Selected same-source context with its identity and original location intact."""
    sources = {row['source'] for row in subset.values()}
    return {eid: row for eid, row in evidence.items()
            if eid not in subset and row['source'] in sources
            and necessary(row)}


def located_block_evidence(evidence, permitted, draft, issues, numbers):
    """Evidence named by a finding, limited to the located block's sources."""
    named = set()
    for number in numbers:
        issue = issues[number]
        block = issue.get('block')
        if type(block) is int and 0 <= block < len(draft['blocks']):
            sources = {evidence[eid]['source'] for eid in draft_mod.block_evidence(draft['blocks'][block])
                       if eid in evidence}
            named.update(eid for eid in issue.get('evidence_ids', [])
                         if eid in permitted and permitted[eid]['source'] in sources)
    return named


def original_cited_sources(evidence, ids):
    """Sources cited by the original sentence or table."""
    return {evidence[eid]['source'] for eid in ids if eid in evidence}
