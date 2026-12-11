"""Freeze a research selection of already published document atoms."""
from pathlib import Path
import argparse
from html import escape
import tempfile
import re

from common import (VERSION, atomic, cli_result, decode, digest, ensure_available,
                    fields, key, load_record, nonempty, publication_files, read_json, reader_location, record_payload,
                    file_digest, run_paths, save_record, seal, write_json, write_jsonl)

VERSION_SELECTION = 'selection-2'
SHARED_SELECTION = 'shared-selection-1'
ROLES = {'direct', 'indirect', 'necessary_context', 'exclude'}
FILES = {'plan.json', 'evidence.jsonl', 'report.html'}


def catalog(project, run):
    from retrieve import read_publication

    plan, audit, atoms, audit_hash = read_publication(project, run, allow_selection=False)
    if not plan.get('atom_version') or audit['status'] == 'blocked':
        raise ValueError('a complete atom catalog is required')
    return plan, audit, atoms, audit_hash


def validate_decisions(decisions, atoms):
    if not isinstance(decisions, dict) or decisions.keys() != atoms.keys():
        raise ValueError('selection decisions must cover every supplied atom exactly')
    for row in decisions.values():
        fields(row, ('role', 'reason'), label='selection decision')
        if not isinstance(row['role'], str) or row['role'] not in ROLES or not nonempty(row['reason']):
            raise ValueError('invalid selection role or missing reason')


def validate_receipts(receipts, decisions):
    if not isinstance(receipts, list): raise ValueError('invalid selection review receipts')
    seen=set()
    for receipt in receipts:
        fields(receipt, ('ids','receipt_hash','result_hash'), label='selection review receipt')
        ids=receipt['ids']
        if (not isinstance(ids,list) or not ids or not all(isinstance(i,str) for i in ids)
                or ids!=sorted(set(ids)) or seen.intersection(ids) or not set(ids)<=decisions.keys()):
            raise ValueError('invalid selection review receipt coverage')
        if not isinstance(receipt['receipt_hash'],str) or not re.fullmatch(r'[0-9a-f]{64}',receipt['receipt_hash']):
            raise ValueError('invalid selection review receipt hash')
        if receipt['result_hash']!=key({'decisions': {i: decisions[i] for i in ids}}):
            raise ValueError('selection decisions differ from reviewed result')
        seen.update(ids)
    if seen!=decisions.keys(): raise ValueError('incomplete selection review receipts')


def selection_plan(catalog_run, catalog_hash, plan, objective, decisions, *, review_receipts=None, policy=None):
    if not nonempty(objective):
        raise ValueError('missing research question and selection scope')
    snapshot = dict(selection_version=VERSION_SELECTION, catalog_run=catalog_run,
                    catalog_audit_hash=catalog_hash, atom_version=plan['atom_version'],
                    objective=objective.strip(), method='full_catalog', decisions=decisions)
    if policy is not None:
        if not isinstance(policy,str) or not re.fullmatch(r'[0-9a-f]{64}',policy): raise ValueError('invalid selection policy')
        snapshot['policy'] = policy
    if review_receipts is not None:
        validate_receipts(review_receipts, decisions)
        snapshot['review_receipts'] = review_receipts
    return snapshot


def selected_atoms(atoms, decisions):
    return {eid: dict(atom, relevance=decisions[eid]['role'], relevance_reason=decisions[eid]['reason'])
            for eid, atom in atoms.items() if decisions[eid]['role'] != 'exclude'}


HAN = re.compile(r'[一-鿿]')


def check_reason_language(decision, objective):
    """A Chinese research question needs Chinese reasons; acronyms and names may stay in Latin script."""
    reason = decision['reason']
    if HAN.search(objective) and len(re.findall(r'[A-Za-z]+', reason)) >= max(1, len(HAN.findall(reason))):
        raise ValueError('write the selection reason in Chinese, the language of the research question')


ROLE_LABELS = {'direct': '直接相关', 'indirect': '间接相关', 'necessary_context': '必要背景'}
REPORT_CSS = ('body{margin:0;background:#eef2f5;color:#172b3b;font:15px/1.7 system-ui,"Microsoft YaHei","Noto Sans CJK SC",sans-serif}'
              'main{max-width:960px;margin:0 auto;background:white;padding:40px 48px 72px}'
              'h1{font-size:28px;line-height:1.3;margin:0 0 12px}.question{font-size:16px;margin:0 0 6px}'
              '.summary{color:#526777;margin:0 0 24px}ol{padding-left:1.6em}li{padding:14px 0;border-top:1px solid #dbe4e8}'
              'li strong{font-size:16px}.meta{font-size:13px;color:#526777;margin:4px 0}'
              '.role{display:inline-block;padding:0 6px;border-radius:4px;background:#e6f0fa;color:#1f4f75}'
              'blockquote{margin:8px 0;padding:6px 12px;border-left:3px solid #c6d2db;background:#f7f9fb;white-space:pre-wrap}'
              '.reason{margin:6px 0 0}.reason span{color:#526777}'
              '@media(max-width:650px){main{padding:20px}}@media print{body{background:white}main{padding:0}}')


def source_title(plan, source):
    """The confirmed bibliographic title of a source; local project selections carry no bibliography."""
    title = plan.get('books', {}).get(source, {}).get('fields', {}).get('title', {}).get('value')
    return title if nonempty(title) else Path(source).name


def render(plan, chosen):
    rows = []
    for atom in chosen.values():
        meta = ' · '.join(escape(part) for part in (
            source_title(plan, atom['source']), reader_location(atom['location']), atom.get('original_institution'),
            ('转引自 ' + atom['attribution']) if atom.get('attribution') else None,
            atom.get('report_title'), atom.get('publication_date')) if part)
        rows.append('<li><strong>' + escape(atom['summary']) + '</strong><p class="meta"><span class="role">'
                    + ROLE_LABELS[atom['relevance']] + '</span> ' + meta + '</p><blockquote>' + escape(atom['quote'])
                    + '</blockquote><p class="reason"><span>选入理由：</span>' + escape(atom['relevance_reason']) + '</p></li>')
    counts = {label: sum(atom['relevance'] == role for atom in chosen.values()) for role, label in ROLE_LABELS.items()}
    summary = (f'逐项审查 {len(plan["decisions"])} 条，选入 {len(chosen)} 条（'
               + '、'.join(f'{label} {count} 条' for label, count in counts.items() if count) + '）。来源未独立核查。')
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><title>研究选证</title><style>'
            + REPORT_CSS + '</style></head><body><main><h1>研究选证</h1><p class="question">' + escape(plan['objective'])
            + '</p><p class="summary">' + summary + '</p><ol>' + ''.join(rows) + '</ol></main></body></html>').encode('utf-8')


def selection_audit(plan, upstream, chosen, files):
    count = len(chosen)
    status = 'provisional'
    return dict(skill_version=VERSION, selection_version=plan['selection_version'], status=status,
                source_truth='unverified', issues=[], documents=upstream['documents'],
                objective=plan['objective'],
                profiles=upstream['profiles'], evidence_count=count,
                selection=dict(method=plan['method'], reviewed=len(plan['decisions']),
                               included=count, excluded=len(plan['decisions']) - count,
                               catalog_status=upstream['status']),
                report=dict(report_status='passed', retrieval_status=status, evidence_count=count, issues=[]),
                files=files)


def publish(project, run, catalog_run, objective, decisions, *, catalog_hash, review_receipts=None,
            return_publication=False, policy=None):
    final, _ = run_paths(project, run, 'retrieve')
    plan, audit, atoms, current_hash = catalog(project, catalog_run)
    if current_hash != catalog_hash:
        raise ValueError('catalog changed since selection began')
    validate_decisions(decisions, atoms)
    snapshot = selection_plan(catalog_run, catalog_hash, plan, objective, decisions, review_receipts=review_receipts, policy=policy)
    if final.exists():
        if load_record(final / 'plan.json') != snapshot:
            raise ValueError('selection run already belongs to a different request')
        from retrieve import read_publication, verify_run
        return read_publication(project, run) if return_publication else verify_run(project, run)
    ensure_available(project, run)
    chosen = selected_atoms(atoms, decisions)
    if not chosen:
        raise ValueError('no evidence matched the research question')
    with tempfile.TemporaryDirectory(prefix='.selection-', dir=final.parent) as area:
        staged = Path(area)
        save_record(staged / 'plan.json', snapshot)
        write_jsonl(staged / 'evidence.jsonl', chosen.values())
        atomic(staged / 'report.html', render(snapshot, chosen))
        result = selection_audit(snapshot, audit, chosen, publication_files(staged))
        write_json(staged / 'audit.json', seal(result))
        staged.rename(final)
    if return_publication:
        # This publication was just validated and atomically written by the same writer.
        return dict(plan, selection=snapshot), result, chosen, file_digest(final / 'audit.json')[0]
    return result


def read_selection(project, run, final, audit, audit_bytes):
    # The report is rendered at publication; verify its sealed bytes by hash.
    captured = dict.fromkeys(("plan.json", "evidence.jsonl"))
    files = publication_files(final, captured=captured)
    if files != audit['files'] or files.keys() != FILES:
        raise ValueError('selection publication file mismatch')
    snapshot = record_payload(decode(captured['plan.json']))
    if snapshot.get('selection_version') == SHARED_SELECTION:
        return read_shared(snapshot, captured, audit, audit_bytes, files)
    fields(snapshot, ('selection_version', 'catalog_run', 'catalog_audit_hash', 'atom_version',
                      'objective', 'method', 'decisions'), ('review_receipts','policy'), label='selection plan')
    if snapshot['catalog_run'] == run:
        raise ValueError('selection cannot reference itself')
    plan, upstream, atoms, catalog_hash = catalog(project, snapshot['catalog_run'])
    if snapshot != selection_plan(snapshot['catalog_run'], catalog_hash, plan,
                                  snapshot['objective'], snapshot['decisions'], review_receipts=snapshot.get('review_receipts'), policy=snapshot.get('policy')):
        raise ValueError('selection catalog or schema mismatch')
    validate_decisions(snapshot['decisions'], atoms)
    chosen = selected_atoms(atoms, snapshot['decisions'])
    if not chosen or list(chosen.values()) != [decode(line) for line in captured['evidence.jsonl'].splitlines()]:
        raise ValueError('selection evidence differs from frozen catalog')
    if audit != selection_audit(snapshot, upstream, chosen, files):
        raise ValueError('selection audit differs from frozen input')
    view = dict(plan, selection=snapshot)
    return view, audit, chosen, digest(audit_bytes)


def shared_audit(plan, chosen, files):
    return selection_audit(plan, {'documents': len(plan['inventory']), 'profiles': plan['profiles'],
                                  'status': 'provisional'}, chosen, files)


def check_shared(plan, chosen):
    from information import evidence_version, validate_context
    fields(plan, ('selection_version','atom_version','objective','method','scope','scope_confirmation',
                  'candidate_versions','decisions','review_receipts','policy','inventory','jobs','profiles',
                  'web_captures','books','verification','increments'), label='shared selection')
    if (plan['selection_version'] != SHARED_SELECTION or plan['method'] != 'shared_scope'
            or not nonempty(plan['objective']) or not nonempty(plan['scope_confirmation'])
            or not isinstance(plan['scope'],dict)):
        raise ValueError('invalid shared selection scope')
    versions = plan['candidate_versions']
    if not isinstance(versions,dict) or any(not re.fullmatch(r'E[0-9a-f]{24}',eid)
            or not isinstance(v,str) or not re.fullmatch(r'[0-9a-f]{64}',v) for eid,v in versions.items()):
        raise ValueError('invalid frozen candidate versions')
    validate_decisions(plan['decisions'], versions)
    validate_receipts(plan['review_receipts'], plan['decisions'])
    included = {eid for eid,row in plan['decisions'].items() if row['role'] != 'exclude'}
    if not included or chosen.keys() != included:
        raise ValueError('shared selection coverage mismatch')
    for eid,atom in chosen.items():
        bare = {k:v for k,v in atom.items() if k not in {'relevance','relevance_reason'}}
        if (atom['id'] != eid or key([atom['source_hash'],bare]) != versions[eid]
                or atom.get('relevance') != plan['decisions'][eid]['role']
                or atom.get('relevance_reason') != plan['decisions'][eid]['reason']):
            raise ValueError('selected evidence differs from frozen version')
    inventory = {r['source']:r['source_hash'] for r in plan['inventory']}
    if inventory != {a['source']:a['source_hash'] for a in chosen.values()} or set(plan['books']) != set(inventory):
        raise ValueError('shared selection source coverage mismatch')
    validate_context(plan['verification'],chosen)
    delta = plan['increments']
    if delta and (set(delta) != {'decisions'} or not delta['decisions'].keys() <= chosen.keys()
            or any(row['evidence_hash'] != evidence_version(chosen[eid]) for eid,row in delta['decisions'].items())):
        raise ValueError('shared selection increment context mismatch')


def publish_shared(project, run, plan, chosen):
    """Export only the selected immutable evidence, never a whole-library catalog."""
    check_shared(plan,chosen)
    final,_ = run_paths(project,run,'retrieve')
    ensure_available(project,run)
    final.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.selection-',dir=final.parent) as area:
        staged = Path(area)
        save_record(staged/'plan.json',plan)
        write_jsonl(staged/'evidence.jsonl',chosen.values())
        atomic(staged/'report.html',render(plan,chosen))
        write_json(staged/'audit.json',seal(shared_audit(plan,chosen,publication_files(staged))))
        staged.rename(final)
    from retrieve import read_publication
    return read_publication(project,run)


def read_shared(plan,captured,audit,audit_bytes,files):
    chosen = {}
    for line in captured['evidence.jsonl'].splitlines():
        atom = decode(line)
        if atom['id'] in chosen:
            raise ValueError('duplicate frozen evidence ID')
        chosen[atom['id']] = atom
    check_shared(plan,chosen)
    if audit != shared_audit(plan,chosen,files):
        raise ValueError('shared selection audit mismatch')
    return dict(plan,selection=plan),audit,chosen,digest(audit_bytes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    parser.add_argument('--run', required=True)
    parser.add_argument('--catalog-run', required=True)
    parser.add_argument('--catalog-audit-hash', required=True)
    parser.add_argument('--question', required=True)
    parser.add_argument('--decisions', required=True)
    args = parser.parse_args()
    raise SystemExit(cli_result(lambda: publish(
        args.project, args.run, args.catalog_run, args.question, read_json(Path(args.decisions)),
        catalog_hash=args.catalog_audit_hash)))


if __name__ == '__main__':
    main()
