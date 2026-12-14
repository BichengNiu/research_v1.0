"""Document validation: the mechanical invariants of sections, the candidate and the publication."""
import re
from datetime import date
from difflib import SequenceMatcher
from urllib.parse import urlsplit

from research_core.common import fields, nonempty, sequence
from research_core.document.syntax import CITE, EID, ID_RUN, MARKER, NOTE, block_lines, count_length, ids, reject_manual_citations, require, strings
from research_core.document.values import fact_text, known, periods, release_date
from research_core.document.attribution import INTERNAL_PROSE, amount_tokens, names_institution, relay, valid_source_name, validate_claim_support
from research_core.document.claims import InvalidAbstract, block_claim_groups, markdown_text, validate_abstract, validate_review
from research_core.document.review import REPEAT_PREFIX, REVIEW_PREFIX, reconcile_review
from research_core.document.coverage import covered_evidence, disclosed_limitations, fact_key, required_importance
from research_core.document.publication import validate_paragraph_lengths


def section_title(title):
    return re.sub(r'^(?:[一二三四五六七八九十百]+、|（[^）]+）|\d+\.\s*)', '', title)


def cross_section_repeats(document, paragraphs, units, evidence):
    """Map each repeated (earlier title, later title, verbatim value) to its repair locations."""
    repeated = {}
    by_paragraph = {p['id']: p['unit_ids'] for p in paragraphs}
    section = None
    first_section = {}
    for kind, node in document['order']:
        if kind == 'heading':
            if node['level'] == 2:
                section = section_title(node['title'])
        elif section:
            for uid in by_paragraph[node]:
                statement, refs = units[uid]
                for eid in refs:
                    row = evidence[eid]
                    key = fact_key(row, statement)
                    if key and set(amount_tokens(row['value_literal'])) & set(amount_tokens(statement)):
                        prior = first_section.setdefault(key, section)
                        if prior != section:
                            repeated.setdefault((prior, section, row['value_literal']), []).append((uid, eid))
    return repeated


def repeat_disclosures(repeats, zh):
    if zh:
        return [f'{REPEAT_PREFIX[zh]}『{prior}』与『{later}』均写入{value}' for prior, later, value in repeats]
    return [f'{REPEAT_PREFIX[zh]}“{prior}” and “{later}” both state {value}' for prior, later, value in repeats]


def unit_statement(text):
    return markdown_text(text.strip().rstrip('。！？；;!?.，,：:').rstrip()).replace('**','')


def validate_sections(document, paragraphs, units, evidence, *, body_only=False):
    """Check heading constraints and return repeats when the section boundaries are available."""
    titles = []
    for kind, node in document['order']:
        if kind == 'heading':
            require(not INTERNAL_PROSE.search(node['title']) and not ID_RUN.search(node['title']),
                    'internal wording in heading: ' + node['title'])
            if node['level'] == 1:
                continue
            title = section_title(node['title'])
            normalized = fact_text(title).removesuffix('并存')
            prefix = fact_text(re.split(r'[，,：:]', title, maxsplit=1)[0])
            for old, old_prefix, old_title in titles:
                same_period = periods(title) == periods(old_title)
                near = min(len(old), len(normalized)) >= 8 and (
                    SequenceMatcher(None, old, normalized).ratio() >= .86
                    or (normalized[:5] == old[:5] and SequenceMatcher(None, old, normalized).ratio() >= .78))
                require(not (normalized == old or (same_period and (near or (len(prefix) >= 7 and prefix == old_prefix)))),
                        f'duplicate section headings: {old_title} / {title}')
            titles.append((normalized, prefix, title))
    return {} if body_only else cross_section_repeats(document, paragraphs, units, evidence)


def validate_candidate(candidate, document, evidence, task, *, body_only=False, finalizing=False):
    fields(candidate, ('units','dispositions','paragraphs','review','limitations','references','notes','abstract'), label='candidate')
    units = {}
    statements = {}
    reverse = {eid: set() for eid in evidence}
    for u in sequence(candidate['units'], 'units'):
        fields(u, ('id','statement','evidence_ids'), label='unit')
        uid = u['id']
        require(isinstance(uid, str) and re.fullmatch(r'S[0-9]{3,}', uid) and uid not in units, 'invalid/duplicate unit ID')
        require(nonempty(u['statement']), 'missing unit statement')
        refs = ids(u['evidence_ids'], EID, uid)
        require(refs <= evidence.keys(), 'unknown evidence in ' + uid)
        units[uid] = refs
        statements[uid] = unit_statement(u['statement'])
        for eid in refs:
            reverse[eid].add(uid)
    dispositions = candidate['dispositions']
    require(isinstance(dispositions, dict) and dispositions.keys() == evidence.keys(), 'dispositions must cover exactly all input evidence')
    for eid, d in dispositions.items():
        fields(d, ('status','important'), ('reason',), 'disposition ' + eid)
        require(type(d['important']) is bool, 'importance must be boolean: ' + eid)
        require(d['important'] or not required_importance(evidence[eid]),
                'selected direct forecast must be important: ' + eid)
        refs = reverse[eid]
        if d['status'] == 'omitted':
            require(not refs and nonempty(d.get('reason')), 'omitted evidence needs reason and no unit: ' + eid)
        else:
            require(d['status'] == 'included' and refs and 'reason' not in d, 'invalid inclusion disposition: ' + eid)
    blocks = document['blocks']
    used_units = set()
    seen = set()
    for p in sequence(candidate['paragraphs'], 'paragraphs'):
        fields(p, ('id','unit_ids'), label='paragraph')
        pid = p['id']
        require(isinstance(pid, str) and pid in blocks and pid not in seen, 'unknown/duplicate paragraph')
        refs = ids(p['unit_ids'], r'S[0-9]{3,}', pid)
        require(refs <= units.keys(), 'unknown unit in ' + pid)
        require(not refs & used_units, 'duplicate unit mapping: '+pid)
        text = '\n'.join(block_lines(blocks[pid]))
        reject_manual_citations(CITE.sub('', text), pid)
        groups=block_claim_groups(blocks[pid],pid)
        require(len(groups)==len(p['unit_ids']), 'one citation cluster required per claim unit: '+pid
                + f" ({len(groups)} clusters, {len(p['unit_ids'])} units)")
        for uid,(statement,cited) in zip(p['unit_ids'],groups):
            require(set(cited)==units[uid], 'citation cluster/claim mismatch: '+pid)
            require(statement==statements[uid], 'claim text mismatch: '+pid+' '+uid)
        # Catch malformed bracket-style references as well as valid-looking unknown IDs.
        require(not re.search(r'\[\^?E[0-9A-Fa-f][^\]\n]*\]', CITE.sub('', text)), 'malformed evidence citation: ' + pid)
        seen.add(pid)
        used_units.update(refs)
    require(seen == blocks.keys() and used_units == units.keys(), 'unmapped paragraph or unused unit')
    require(list(blocks) == [p['id'] for p in candidate['paragraphs']], 'paragraph order mismatch')
    # A table row is read with its header row, which may name the institution of each column.
    naming = dict(statements)
    for p in candidate['paragraphs']:
        if blocks[p['id']]['kind'] == 'table':
            header = ' '.join(blocks[p['id']]['rows'][0])
            naming.update({uid: header + ' ' + statements[uid] for uid in p['unit_ids']})
    unnamed = [f'{uid} cites {eid} from {evidence[eid]["original_institution"]}'
               + (f' relayed by {relay(evidence[eid])}' if relay(evidence[eid]) else '')
               for uid, refs in units.items() for eid in sorted(refs)
               if nonempty(evidence[eid].get('original_institution'))
               and not (names_institution(naming[uid], evidence[eid]['original_institution'], evidence[eid]['quote'])
                        and (not relay(evidence[eid])
                             or names_institution(naming[uid], relay(evidence[eid]), evidence[eid]['quote'])))]
    require(not unnamed, 'each claim must name the original institution of its cited evidence and the citing '
            'report of a relayed figure; keep different institutions in separately attributed claims: '
            + '; '.join(unnamed))
    claim_errors = []
    for uid, refs in units.items():
        try:
            validate_claim_support(statements[uid], refs, evidence, uid)
        except ValueError as exc:
            claim_errors.append(str(exc))
    # Report every failing sentence together so one bounded repair can correct the whole section.
    require(not claim_errors, '; '.join(claim_errors))
    repeats = validate_sections(document, candidate['paragraphs'],
                                {uid: (statements[uid], refs) for uid, refs in units.items()}, evidence,
                                body_only=body_only)
    # A no-evidence/no-inclusion result is explicit, not a fabricated factual paragraph.
    review = candidate['review']
    validate_review(review)
    strings(candidate['limitations'], 'limitations', allow_empty=True)
    zh = task['language'].lower().startswith('zh')
    covered = covered_evidence(candidate['units'], evidence)
    limitations, reconciled_review = reconcile_review(candidate['limitations'], review, covered, evidence)
    recorded = {text.removeprefix(REVIEW_PREFIX) for text in candidate['limitations'] if text.startswith(REVIEW_PREFIX)}
    require(set(review['unresolved']) <= recorded,
            'unresolved semantic review does not match current body disclosures')
    disclosed = disclosed_limitations(limitations, dispositions, evidence, zh, covered)
    missing_repeats = [text for text in repeat_disclosures(repeats, zh) if text not in disclosed]
    require(not missing_repeats, 'repeated quantitative fact across sections must be disclosed: '
            + '; '.join(missing_repeats))
    require(finalizing or candidate['limitations'] == disclosed,
            'limitations must disclose exactly the current important omissions')
    included = {eid for eid, d in dispositions.items() if d['status'] != 'omitted'}
    if body_only:
        require(candidate['abstract'] == '', 'section body must not contain an abstract')
    else:
        try:
            validate_abstract(candidate['abstract'], included, evidence)
        except ValueError as exc:
            raise InvalidAbstract(str(exc)) from exc
    important={eid for eid,d in dispositions.items() if d['important']}
    required={eid for eid in important if required_importance(evidence[eid])}  # program floor; the rest is model-reported
    suggested=important-required
    # The check is unchanged for a section with program-required evidence; one holding only model suggestions is not blocked.
    require(not required or bool(important & included), 'all important evidence omitted; revise task scope or candidate')
    tree = document['tree']
    validate_publication(candidate, document['text'], evidence, included)
    validate_paragraph_lengths(candidate, document, evidence, zh)
    candidate['limitations'] = disclosed
    candidate['review'] = reconciled_review
    metric = 'han_characters' if task['language'].lower().startswith('zh') else 'words'
    count = count_length('\n'.join(line for b in blocks.values() for line in block_lines(b)), metric)
    omitted = {eid for eid, d in dispositions.items() if d['status'] == 'omitted'}
    return {'body_length': {'metric': metric, 'count': count}, 'evidence_count': len(evidence),
            'disposition_count': len(dispositions), 'disposition_coverage': 1.0 if evidence else None,
            'important_count': len(important), 'important_included_count': len(important & covered),
            'important_inclusion_rate': len(important & covered) / len(important) if important else None,
            'required_important_count': len(required), 'required_important_included_count': len(required & covered),
            'required_inclusion_rate': len(required & covered) / len(required) if required else None,
            'suggested_important_count': len(suggested), 'suggested_important_included_count': len(suggested & covered),
            'suggested_inclusion_rate': len(suggested & covered) / len(suggested) if suggested else None,
            'omitted_count': len(omitted), 'paragraph_count': len(blocks), 'unit_count': len(units),
            'abstract_length': {'metric': metric, 'count': count_length(candidate['abstract'],metric)},
            'logic_node_count': len(tree)}


def validate_publication(candidate, markdown, evidence, included):
    mapped = set()
    identities = set()
    urls=set()
    for r in sequence(candidate['references'], 'references'):
        fields(r, ('author','date','title','provenance','evidence_ids'), ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'), 'reference')
        for key in ('author','date','title'):
            require(r[key] is None or nonempty(r[key]), 'invalid reference ' + key)
        for key in ('short_author','publisher','url','description','type','container','volume','issue','pages','editors','edition'):
            require(key not in r or nonempty(r[key]), 'invalid optional reference ' + key)
        require(not any(re.search(r'\[!N|\[E[0-9a-f]{24}\]|\*\*', v) for k, v in r.items() if isinstance(v, str) and k not in {'url','provenance'}), 'reserved inline marker in bibliography metadata')
        require(nonempty(r['provenance']), 'reference metadata provenance required')
        require(r['title'] or r.get('description'), 'missing title requires factual bracketed description')
        require(not r.get('short_author') or r['author'], 'short author requires known author')
        for key in ('author', 'short_author', 'publisher'):
            require(not r.get(key) or valid_source_name(r[key]), 'invalid institution in reference ' + key)
        kind = r.get('type', 'report')
        require(kind in {'report','book','journal_article','chapter','webpage'}, 'unsupported reference type')
        allowed = {'report':{'edition'},'book':{'edition'},'journal_article':{'container','volume','issue','pages'},'chapter':{'container','editors','pages','edition'},'webpage':set()}[kind]
        require(set(r) & {'container','volume','issue','pages','editors','edition'} <= allowed, 'metadata fields incompatible with reference type')
        if kind in {'journal_article','chapter'}:
            require(nonempty(r.get('container')), 'container title required for journal/chapter')
        if kind == 'chapter':
            require(nonempty(r.get('editors')), 'chapter editor(s) required')
        d = r['date']
        if d:
            require(re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', d), 'invalid publication date')
            date.fromisoformat(d + ('-01-01' if len(d)==4 else '-01' if len(d)==7 else ''))
        if r.get('url'):
            u = urlsplit(r['url'])
            require(u.scheme in {'http','https'} and u.netloc and not u.username and not u.password and not any(c.isspace() for c in r['url']), 'unsafe bibliography URL')
            url_id=u._replace(fragment='').geturl()
            require(url_id not in urls, 'duplicate bibliography URL; merge evidence IDs')
            urls.add(url_id)
        refs = ids(r['evidence_ids'], EID, 'reference evidence')
        require(refs <= included and not refs & mapped, 'reference evidence must map once to an included evidence ID')
        mapped.update(refs)
        for eid in refs:
            row = evidence[eid]
            for key in ('original_institution', 'attribution'):
                institution = known(row.get(key))
                require(not institution or all(valid_source_name(name) for name in institution.split('、')),
                        'invalid cited institution in evidence: ' + eid)
            if release := release_date(row.get('publication_date'), eid):
                require(d and (d.startswith(release) or release.startswith(d)), 'reference date conflicts with evidence: ' + eid)
        normalized=lambda v: re.sub(r'\s+','',v or '').strip('《》').casefold()
        ident = (normalized(r.get('author')),normalized(r.get('title') or r.get('description')),r.get('date'),normalized(r.get('container')),r.get('volume'),r.get('issue'),r.get('pages'),r.get('edition'))
        require(ident not in identities, 'duplicate bibliography work; merge evidence IDs')
        identities.add(ident)
    require(mapped == included, 'bibliography must cover all and only included evidence')
    notes = {}
    for n in sequence(candidate['notes'], 'notes'):
        fields(n, ('id','text'), label='note')
        require(isinstance(n['id'], str) and re.fullmatch(r'N[0-9]{3,}', n['id']) and n['id'] not in notes and nonempty(n['text']), 'invalid note')
        require(not CITE.search(n['text']) and not NOTE.search(n['text']), 'notes cannot hide unmapped evidence or nest notes')
        notes[n['id']] = n['text']
    markers = NOTE.findall(markdown)
    require(len(markers) == len(set(markers)) and set(markers) == notes.keys(), 'note markers must match notes one-to-one')
    require('[!N' not in NOTE.sub('', markdown), 'malformed note marker')
    # Candidate is plain Markdown; generated links are exclusively owned by the renderer.
    require(not re.search(r'\]\s*\(|\[\^|<[^\n]*>', MARKER.sub('', markdown)), 'candidate links, footnotes or HTML are not allowed')
