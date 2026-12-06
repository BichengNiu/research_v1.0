"""Freeze a research selection of already published document atoms."""
from pathlib import Path
import argparse
from html import escape
import tempfile
import re

from common import (VERSION, atomic, canonical, cli_result, decode, digest, ensure_available,
                    fields, key, nonempty, publication_files, read_json, record_payload, file_digest,
                    run_paths, save_record, seal, write_json, write_jsonl)

VERSION_SELECTION = 'selection-2'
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


def render(plan, chosen):
    rows = []
    for atom in chosen.values():
        values = [escape(atom[field]) for field in
                  ('summary', 'source', 'location', 'quote', 'relevance_reason')]
        rows.append('<li><strong>' + values[0] + '</strong><p>' + values[1] + ' · ' +
                    values[2] + '</p><blockquote>' + values[3] + '</blockquote><p>' + values[4] + '</p></li>')
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>研究选证</title>'
            '<main><h1>研究选证</h1><p>' + escape(plan['objective']) + '</p><p>' +
            f'逐项审查 {len(plan["decisions"])} 条，选入 {len(chosen)} 条。来源未独立核查。' +
            '</p><ol>' + ''.join(rows) + '</ol></main></html>').encode('utf-8')


def selection_audit(plan, upstream, chosen, files):
    count = len(chosen)
    status = 'provisional'
    return dict(skill_version=VERSION, selection_version=VERSION_SELECTION, status=status,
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
        if record_payload(read_json(final / 'plan.json')) != snapshot:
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
