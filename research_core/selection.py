"""Freeze a research selection of already published document atoms."""
from pathlib import Path
from html import escape
import tempfile
import re

from research_core.common import (VERSION, atomic, decode, digest, ensure_available, fields, figure_value,
                    institution_label, key, load_record, nonempty, period_key, publication_files, reader_location, record_payload, run_paths, save_record, seal, write_json, write_jsonl, unit_doubt, unit_notice)

VERSION_SELECTION = 'selection-2'
SHARED_SELECTION = 'shared-selection-1'
ROLES = {'direct', 'indirect', 'necessary_context', 'exclude'}
FILES = {'plan.json', 'evidence.jsonl', 'report.html'}


def catalog(project, run):
    from research_core.retrieve import read_publication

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
              '.reason{margin:6px 0 0}.reason span{color:#526777}h2{font-size:20px;margin:32px 0 8px}'
              '.table-wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}'
              'th,td{border-top:1px solid #dbe4e8;padding:6px 8px;text-align:left;vertical-align:top}'
              'th{background:#f2f6f8}tr.excluded td{color:#7a8a96}'
              '@media(max-width:650px){main{padding:20px}}@media print{body{background:white}main{padding:0}}')


def source_title(plan, source):
    """The confirmed bibliographic title of a source; local project selections carry no bibliography."""
    title = plan.get('books', {}).get(source, {}).get('fields', {}).get('title', {}).get('value')
    return title if nonempty(title) else Path(source).name


def atom_meta(plan, atom):
    return ' · '.join(escape(part) for part in (
        source_title(plan, atom['source']), reader_location(atom['location']), atom.get('original_institution'),
        ('转引自 ' + atom['attribution']) if atom.get('attribution') else None,
        atom.get('report_title'), atom.get('publication_date')) if part)


FORECAST = '预测/估计数据'


def stated(value, missing):
    return value if nonempty(value) and value != 'unknown' else missing


def forecast_coverage(candidates, decisions):
    """Institution × indicator × period of every reviewed forecast; a cell is frozen when any of its records is selected."""
    cells = {}
    for eid, atom in candidates.items():
        if atom.get('information_type') != FORECAST or atom.get('value') is None:
            continue
        group = (stated(institution_label(atom), '未注明机构'), stated(atom.get('indicator'), '未注明指标'),
                 period_key(stated(atom.get('reference_period'), '未注明期间')))
        cell = cells.setdefault(group, dict(institution=group[0], indicator=group[1], period=group[2], values=[],
                                            roles=set(), evidence_ids=[]))
        if figure_value(atom) not in cell['values']:
            cell['values'].append(figure_value(atom))
        cell['roles'].add(decisions[eid]['role'])
        cell['evidence_ids'].append(eid)
    rows = []
    for group in sorted(cells):
        cell = cells[group]
        roles = [role for role in ROLE_LABELS if role in cell['roles']]
        rows.append(dict(cell, roles=roles, status='frozen' if roles else 'excluded'))
    return rows


def coverage_status(row):
    return '已选（' + '、'.join(ROLE_LABELS[role] for role in row['roles']) + '）' if row['roles'] else '排除'


def render_coverage(rows):
    if not rows:
        return '<p class="summary">候选信息中没有带数值的预测/估计数据。</p>'
    frozen = sum(row['status'] == 'frozen' for row in rows)
    body = ''.join('<tr class="' + row['status'] + '"><td>' + '</td><td>'.join(escape(cell) for cell in (
        row['institution'], row['indicator'], row['period'], '；'.join(row['values']), coverage_status(row)))
        + f'</td><td>{len(row["evidence_ids"])}</td></tr>' for row in rows)
    return (f'<p class="summary">候选中的预测/估计数据共 {len(rows)} 组（机构 × 指标 × 期间），已选 {frozen} 组，'
            f'整组排除 {len(rows) - frozen} 组。</p><div class="table-wrap"><table class="coverage"><thead><tr>'
            '<th>机构</th><th>指标</th><th>期间</th><th>取值</th><th>状态</th><th>条数</th></tr></thead><tbody>'
            + body + '</tbody></table></div>')


def page(title, body):
    return ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><title>' + escape(title)
            + '</title><style>' + REPORT_CSS + '</style></head><body><main><h1>' + escape(title) + '</h1>'
            + body + '</main></body></html>').encode('utf-8')


def unit_marks(chosen):
    """The doubted units frozen with a selection. Its report re-renders from the plan, so one published without
    marks stays byte-identical."""
    doubted = sorted(eid for eid, atom in chosen.items() if unit_doubt(atom))
    return {'unit_doubts': doubted} if doubted else {}


def check_unit_marks(plan, chosen):
    if not set(plan.get('unit_doubts', ())) <= chosen.keys():
        raise ValueError('unit marks must name selected evidence')


def render(plan, chosen, candidates):
    """Selected evidence with reasons, the forecast coverage of all candidates, and every exclusion with its reason."""
    decisions = plan['decisions']
    marked = set(plan.get('unit_doubts', ()))
    rows = []
    for atom in chosen.values():
        rows.append('<li><strong>' + escape(atom['summary']) + '</strong><p class="meta"><span class="role">'
                    + ROLE_LABELS[atom['relevance']] + '</span> ' + atom_meta(plan, atom) + '</p><blockquote>'
                    + escape(atom['quote']) + '</blockquote>'
                    + ('<p class="meta"><strong>⚠ 单位待核：' + escape(atom['unit']) + '</strong></p>' if atom['id'] in marked else '')
                    + '<p class="reason"><span>选入理由：</span>'
                    + escape(atom['relevance_reason']) + '</p></li>')
    excluded = [eid for eid in candidates if decisions[eid]['role'] == 'exclude']
    dropped = ''.join('<li><strong>' + escape(candidates[eid]['summary']) + '</strong><p class="meta">'
                      + atom_meta(plan, candidates[eid]) + '</p><p class="reason"><span>排除理由：</span>'
                      + escape(decisions[eid]['reason']) + '</p></li>' for eid in excluded)
    counts = {label: sum(atom['relevance'] == role for atom in chosen.values()) for role, label in ROLE_LABELS.items()}
    summary = (f'逐项审查 {len(decisions)} 条，选入 {len(chosen)} 条（'
               + '、'.join(f'{label} {count} 条' for label, count in counts.items() if count)
               + f'），未选入 {len(excluded)} 条。来源未独立核查。')
    doubted = [atom for atom in chosen.values() if atom['id'] in marked]
    if doubted:
        summary += (f'</p><p class="summary"><strong>单位待核 {len(doubted)} 条</strong></p><ul>'
                    + ''.join('<li>' + escape(unit_notice(atom)) + '</li>' for atom in doubted) + '</ul><p class="summary">')
    return page('相关信息选取', '<p class="question">' + escape(plan['objective']) + '</p><p class="summary">' + summary
                + '</p><h2>核心预测覆盖</h2>' + render_coverage(forecast_coverage(candidates, decisions))
                + f'<h2>选入的信息（{len(chosen)} 条）</h2><ol>' + ''.join(rows) + '</ol>'
                + f'<h2>未选入的信息及排除理由（{len(excluded)} 条）</h2>'
                + (f'<ol class="excluded">{dropped}</ol>' if excluded else '<p class="summary">没有排除的信息。</p>'))


DECISION_LABELS = dict(ROLE_LABELS, exclude='排除')
CHANGE_LABELS = {'added': '新增', 'removed': '减少', 'role': '相关性改变'}


def selection_diff(base, current, candidates):
    """Evidence the current selection added, dropped or re-classified against the base, with both runs' reasons."""
    def kept(decision):
        return decision is not None and decision['role'] != 'exclude'

    rows = []
    for eid in candidates:
        old, new = base['decisions'].get(eid), current['decisions'].get(eid)
        if kept(old) == kept(new) and (not kept(new) or old['role'] == new['role']):
            continue
        change = 'role' if kept(old) and kept(new) else 'added' if kept(new) else 'removed'
        versions = [plan.get('candidate_versions', {}).get(eid) for plan in (base, current)]
        rows.append(dict(id=eid, change=change, base=old, current=new,
                         version_changed=None not in versions and versions[0] != versions[1]))
    included = [{eid for eid, row in plan['decisions'].items() if row['role'] != 'exclude'} for plan in (base, current)]
    return dict(base_included=len(included[0]), current_included=len(included[1]),
                shared=len(included[0] & included[1]),
                **{change: sum(row['change'] == change for row in rows) for change in CHANGE_LABELS}, rows=rows)


def decision_text(decision):
    if decision is None:
        return '不在候选范围'
    return DECISION_LABELS[decision['role']] + '：' + decision['reason']


def render_diff(base_label, current_label, diff, candidates, books):
    """Readable diff of two selections; books are the bibliographies of both selections' sources."""
    plan = {'books': books}
    sections = []
    for change, label in CHANGE_LABELS.items():
        items = [row for row in diff['rows'] if row['change'] == change]
        if not items:
            continue
        sections.append(f'<h2>{label}（{len(items)} 条）</h2><ol>' + ''.join(
            '<li><strong>' + escape(candidates[row['id']]['summary']) + '</strong><p class="meta">'
            + atom_meta(plan, candidates[row['id']]) + ('（两次审查的信息版本不同）' if row['version_changed'] else '')
            + '</p><p class="reason"><span>' + escape(base_label) + '：</span>' + escape(decision_text(row['base']))
            + '</p><p class="reason"><span>' + escape(current_label) + '：</span>'
            + escape(decision_text(row['current'])) + '</p></li>' for row in items) + '</ol>')
    summary = (f'{escape(base_label)} 选入 {diff["base_included"]} 条，{escape(current_label)} 选入 '
               f'{diff["current_included"]} 条，共有 {diff["shared"]} 条。相对前者，后者新增 {diff["added"]} 条、'
               f'减少 {diff["removed"]} 条、相关性改变 {diff["role"]} 条。')
    return page('相关信息选取差异', '<p class="summary">' + summary + '</p>'
                + (''.join(sections) or '<p class="summary">两次选取的证据与相关性完全一致。</p>'))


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
            policy=None):
    final, _ = run_paths(project, run, 'retrieve')
    plan, audit, atoms, current_hash = catalog(project, catalog_run)
    if current_hash != catalog_hash:
        raise ValueError('catalog changed since selection began')
    validate_decisions(decisions, atoms)
    snapshot = selection_plan(catalog_run, catalog_hash, plan, objective, decisions, review_receipts=review_receipts, policy=policy)
    if final.exists():
        published = load_record(final / 'plan.json')
        published.pop('unit_doubts', None)
        if published != snapshot:
            raise ValueError('selection run already belongs to a different request')
        from research_core.retrieve import verify_run
        return verify_run(project, run)
    ensure_available(project, run)
    chosen = selected_atoms(atoms, decisions)
    if not chosen:
        raise ValueError('no evidence matched the research question')
    snapshot.update(unit_marks(chosen))
    with tempfile.TemporaryDirectory(prefix='.selection-', dir=final.parent) as area:
        staged = Path(area)
        save_record(staged / 'plan.json', snapshot)
        write_jsonl(staged / 'evidence.jsonl', chosen.values())
        atomic(staged / 'report.html', render(snapshot, chosen, atoms))
        result = selection_audit(snapshot, audit, chosen, publication_files(staged))
        write_json(staged / 'audit.json', seal(result))
        staged.rename(final)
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
                      'objective', 'method', 'decisions'), ('review_receipts','policy','unit_doubts'), label='selection plan')
    if snapshot['catalog_run'] == run:
        raise ValueError('selection cannot reference itself')
    plan, upstream, atoms, catalog_hash = catalog(project, snapshot['catalog_run'])
    requested = {name: value for name, value in snapshot.items() if name != 'unit_doubts'}
    if requested != selection_plan(snapshot['catalog_run'], catalog_hash, plan,
                                  snapshot['objective'], snapshot['decisions'], review_receipts=snapshot.get('review_receipts'), policy=snapshot.get('policy')):
        raise ValueError('selection catalog or schema mismatch')
    validate_decisions(snapshot['decisions'], atoms)
    chosen = selected_atoms(atoms, snapshot['decisions'])
    check_unit_marks(snapshot, chosen)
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
    from research_core.information import evidence_version, validate_context
    fields(plan, ('selection_version','atom_version','objective','method','scope','scope_confirmation',
                  'candidate_versions','decisions','review_receipts','policy','inventory','jobs','profiles',
                  'web_captures','books','verification','increments'), ('unit_doubts',), label='shared selection')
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
    check_unit_marks(plan, chosen)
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


def publish_shared(project, run, plan, chosen, candidates):
    """Export only the selected immutable evidence, never a whole-library catalog.

    The reviewed candidates feed the report's exclusions and forecast coverage; they are not exported.
    """
    check_shared(plan,chosen)
    if candidates.keys() != plan['decisions'].keys():
        raise ValueError('selection report candidates differ from the reviewed decisions')
    final,_ = run_paths(project,run,'retrieve')
    ensure_available(project,run)
    final.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.selection-',dir=final.parent) as area:
        staged = Path(area)
        save_record(staged/'plan.json',plan)
        write_jsonl(staged/'evidence.jsonl',chosen.values())
        atomic(staged/'report.html',render(plan,chosen,candidates))
        write_json(staged/'audit.json',seal(shared_audit(plan,chosen,publication_files(staged))))
        staged.rename(final)
    from research_core.retrieve import read_publication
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
