#!/usr/bin/env python3
"""Evidence-grounded analysis workflow. Host makes semantic decisions; stdlib gates publication."""
import argparse
import html
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'research-retrieve/scripts'))
sys.path.insert(0, str(ROOT / 'research-synthesize/scripts'))
import common
import information
import increments
import synthesize

VERSION = '0.1.0'
SCHEMA = 'analysis-2'
FAMILIES = set('organization divergence diagnostic causal strategic systems forecasting critical'.split())
FILES = {'analysis.json', 'analysis.md', 'analysis.html'}
QUALITY = ('blocked', 'provisional', 'passed')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def texts(items, label, empty=True):
    require(isinstance(items, list) and (empty or bool(items)) and all(common.nonempty(x) for x in items), 'invalid ' + label)
    require(len(set(items)) == len(items), 'duplicate ' + label)
    return items


def text_fields(obj, names):
    require(all(common.nonempty(obj[n]) for n in names), 'missing text: ' + ', '.join(names))


def records(items, label):
    require(isinstance(items, list) and all(isinstance(x, dict) for x in items), 'invalid ' + label)
    return items


def refs(items, allowed, label, empty=True):
    require(set(texts(items, label, empty)) <= set(allowed), 'unknown reference: ' + label)


def ids(rows, prefix):
    result = set()
    for row in rows:
        i = row['id']
        require(isinstance(i, str) and re.fullmatch(prefix + r'[0-9]{3,}', i) and i not in result, 'invalid/duplicate ID')
        result.add(i)
    return result


def task_config(task):
    keys = ('objective', 'language', 'scope_confirmation')
    common.fields(task, keys, label='analysis task')
    text_fields(task, keys)
    return task


def contract_config(contract):
    keys = ('question', 'scope', 'purpose', 'criteria', 'constraints')
    common.fields(contract, keys, label='research contract')
    text_fields(contract, keys)
    return contract


def upstream(project, retrieve_run, synthesis_run=None):
    snapshot, evidence = synthesize.upstream(project, retrieve_run)
    result = {'retrieve': snapshot, 'synthesis': None, 'status': snapshot['retrieval_status']}
    if synthesis_run is not None:
        folder, _ = common.run_paths(project, synthesis_run, 'synthesize')
        data = common.unseal(common.read_json(folder / 'synthesis.json'))
        require(data['input']['retrieve_run'] == retrieve_run, 'synthesis does not use requested retrieval')
        checked = synthesize._reuse(project, retrieve_run, synthesis_run, data['task'], verified=(snapshot, evidence), historical=True)
        require(checked['status'] in QUALITY and 'output' in checked, 'synthesis validation failed')
        result['synthesis'] = {'run': synthesis_run, 'hash': common.file_digest(folder / 'synthesis.json')[0],
                               'status': checked['status']}
        result['status'] = min((result['status'], checked['status']), key=QUALITY.index)
    return result, evidence


def paths(project, run):
    return common.run_paths(project, run, 'analyze')


def prepare(project, retrieve_run, synthesis_run, run, task):
    final, work = paths(project, run)
    common.ensure_available(project, run)
    snapshot, evidence = upstream(project, retrieve_run, synthesis_run)
    request = dict(schema_version=SCHEMA, skill_version=VERSION, run=run, input=snapshot,
                   task=task_config(task))
    if verification := information.verification_context(project, evidence, run=retrieve_run):
        request['verification'] = verification
    if delta := increments.context(project, retrieve_run, evidence):
        request['increments'] = delta
    work.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.prepare-', dir=work.parent) as tmp:
        stage = Path(tmp) / 'work'
        stage.mkdir()
        common.save_record(stage / 'request.json', request)
        common.write_json(stage / 'research.json', common.seal(dict(revision=0, directions=[], recommendation='', decisions=[],
                          proposal=None, next_question=None, confirmed=False, gaps=[])))
        require(not final.exists() and not work.exists(), 'run occupied')
        stage.rename(work)
    return {'status': 'prepared', 'work': str(work)}


def request_input(project, run, request):
    common.fields(request, ('schema_version','skill_version','run','input','task'), ('verification','increments'), label='request')
    require(request['schema_version'] == SCHEMA and request['skill_version'] == VERSION and request['run'] == run, 'invalid request identity')
    task_config(request['task'])
    s = request['input']['synthesis']
    current, evidence = upstream(project, request['input']['retrieve']['retrieve_run'], s['run'] if s else None)
    require(current == request['input'], 'frozen upstream changed')
    information.validate_context(request.get('verification', {}), evidence)
    if request.get('increments') and request['increments'] != increments.context(project, request['input']['retrieve']['retrieve_run'], evidence):
        raise ValueError('frozen increment context changed')
    return evidence


def context(project, run):
    _, work = paths(project, run)
    request = common.load_record(work / 'request.json')
    evidence = request_input(project, run, request)
    research = common.unseal(common.read_json(work / 'research.json'))
    validate_research(research, evidence)
    return request, research, evidence


def validate_research(state, evidence):
    common.fields(state, ('revision','directions','recommendation','decisions','proposal','next_question','confirmed','gaps'), label='research')
    require(type(state['revision']) is int and state['revision'] >= 0 and type(state['confirmed']) is bool, 'invalid dialogue state')
    require(isinstance(state['recommendation'], str), 'invalid recommendation')
    for row in records(state['directions'], 'directions'):
        keys = ('question','value','hypothesis','method','gap','limitation')
        common.fields(row, (*keys, 'evidence_ids'), label='direction')
        text_fields(row, keys)
        refs(row['evidence_ids'], evidence, 'direction evidence')
    require(len({d['question'] for d in state['directions']}) == len(state['directions']), 'duplicate directions')
    require(not state['directions'] or common.nonempty(state['recommendation']), 'missing recommendation')
    for row in records(state['decisions'], 'decisions'):
        common.fields(row, ('question','answer'), label='decision')
        text_fields(row, ('question','answer'))
    questions = [x['question'] for x in state['decisions']]
    require(len(questions) == len(set(questions)), 'duplicate answered question')
    if state['proposal'] is not None:
        contract_config(state['proposal'])
    if state['next_question'] is not None:
        q = state['next_question']
        common.fields(q, ('question','recommendation'), label='next question')
        text_fields(q, ('question','recommendation'))
        require(q['question'] not in questions, 'question already answered')
    texts(state['gaps'], 'research gaps')
    require(not state['confirmed'] or (state['proposal'] is not None and state['next_question'] is None), 'unresolved confirmation')


def write_research(project, run, state, expected_revision):
    _, old, evidence = context(project, run)
    require(old['revision'] == expected_revision and not old['confirmed'], 'stale or confirmed dialogue')
    validate_research(state, evidence)
    require(state['revision'] == expected_revision + 1 and not state['confirmed'], 'invalid dialogue revision/confirmation')
    require(state['decisions'][:len(old['decisions'])] == old['decisions'], 'decision history changed')
    added = state['decisions'][len(old['decisions']):]
    require(len(added) <= 1, 'only one recorded response per revision')
    if old['next_question'] is not None:
        require(len(added) == 1 and added[0]['question'] == old['next_question']['question'], 'pending question not answered')
    elif added:
        require(added[0]['question'] == f"修改研究契约（第{expected_revision}轮）", 'invalid unsolicited revision record')
    _, work = paths(project, run)
    common.write_json(work / 'research.json', common.seal(state), overwrite=True)
    return state


def confirm(project, run, expected_revision):
    _, state, evidence = context(project, run)
    require(not state['confirmed'] and state['revision'] == expected_revision and state['proposal'] is not None and state['next_question'] is None, 'research contract not ready')
    state = dict(state, confirmed=True, revision=expected_revision + 1)
    validate_research(state, evidence)
    _, work = paths(project, run)
    common.write_json(work / 'research.json', common.seal(state), overwrite=True)
    return state


def used_evidence(candidate):
    used = {e for m in candidate['methods'] for e in m['evidence_ids']}
    for row in candidate['hypotheses'] + candidate['judgments']:
        used.update(row['supporting_evidence'] + row['contradicting_evidence'])
    return used


def validate_artifact(artifact):
    require(isinstance(artifact, dict), 'method artifact must be structured')
    if artifact.get('format') == 'text':
        common.fields(artifact, ('format','text'), label='text artifact')
        text_fields(artifact, ('text',))
    else:
        common.fields(artifact, ('format','columns','rows'), label='table artifact')
        require(artifact['format'] == 'table', 'invalid artifact format')
        cols = texts(artifact['columns'], 'table columns', False)
        rows = artifact['rows']
        require(isinstance(rows,list) and bool(rows), 'empty method table')
        for row in rows:
            require(isinstance(row,list) and len(row)==len(cols) and all(common.nonempty(x) for x in row), 'invalid method table row')


def validate_candidate(candidate, evidence):
    common.fields(candidate, ('methods','hypotheses','judgments','dispositions','gaps','review','limitations'), label='candidate')
    methods = records(candidate['methods'], 'methods')
    hypotheses = records(candidate['hypotheses'], 'hypotheses')
    judgments = records(candidate['judgments'], 'judgments')
    require(bool(methods) and bool(judgments), 'missing method/judgment')
    mids, hids = ids(methods, 'M'), ids(hypotheses, 'H')
    ids(judgments, 'J')
    for row in methods:
        common.fields(row, ('id','family','name','rationale','artifact','limitations','evidence_ids'), label='method')
        require(row['family'] in FAMILIES, 'unsupported method family')
        text_fields(row, ('name','rationale'))
        validate_artifact(row['artifact'])
        texts(row['limitations'], 'method limitations')
        refs(row['evidence_ids'], evidence, 'method evidence')
    for row in hypotheses:
        common.fields(row, ('id','statement','supporting_evidence','contradicting_evidence','assessment'), label='hypothesis')
        text_fields(row, ('statement','assessment'))
        for k in ('supporting_evidence','contradicting_evidence'):
            refs(row[k], evidence, k)
        require(not set(row['supporting_evidence']) & set(row['contradicting_evidence']), 'conflicting hypothesis evidence roles')
    for row in judgments:
        keys = ('id','kind','statement','method_ids','hypothesis_ids','supporting_evidence','contradicting_evidence',
                'assumptions','rationale','alternatives','confidence','confidence_basis','limitations','revision_triggers')
        common.fields(row, keys, ('time_horizon','conditions'), label='judgment')
        if row['kind'] == 'prediction':
            text_fields(row, ('time_horizon',))
            texts(row['conditions'], 'prediction conditions', False)
        else:
            require(not ({'time_horizon','conditions'} & set(row)), 'forecast fields require prediction')
        text_fields(row, ('statement','rationale','confidence_basis'))
        require(row['kind'] in ('inference','judgment','prediction','unknown'), 'invalid judgment type')
        require(row['confidence'] in ('high','moderate','low','unknown'), 'invalid confidence')
        unknown = row['kind'] == 'unknown'
        require(unknown == (row['confidence'] == 'unknown'), 'unknown/confidence mismatch')
        refs(row['method_ids'], mids, 'method references', False)
        refs(row['hypothesis_ids'], hids, 'hypothesis references')
        refs(row['supporting_evidence'], evidence, 'support', unknown)
        refs(row['contradicting_evidence'], evidence, 'contradiction')
        require(not set(row['supporting_evidence']) & set(row['contradicting_evidence']), 'conflicting judgment evidence roles')
        for k in ('assumptions','alternatives','limitations','revision_triggers'):
            texts(row[k], k, not (k == 'revision_triggers' or (unknown and k == 'limitations')))
    dispositions = candidate['dispositions']
    require(isinstance(dispositions,dict) and set(dispositions)==set(evidence), 'evidence disposition coverage mismatch')
    used = used_evidence(candidate)
    for eid, disposition in dispositions.items():
        common.fields(disposition, ('status','reason'), label='evidence disposition')
        text_fields(disposition, ('reason',))
        require(disposition['status']==('used' if eid in used else 'unused'), 'inconsistent evidence disposition')
    for gap in records(candidate['gaps'], 'gaps'):
        common.fields(gap, ('question','missing','priority','supplement','status'), label='gap')
        text_fields(gap, ('question','missing','supplement'))
        require(gap['priority'] in ('high','medium','low') and gap['status'] in ('open','resolved','unavailable'), 'invalid gap')
    review = candidate['review']
    common.fields(review, ('method','origin','findings','corrections','unresolved'), ('first_context','second_context'), label='review')
    text_fields(review, ('origin',))
    require(review['method'] in ('same_context','independent_context'), 'invalid review method')
    if review['method'] == 'independent_context':
        text_fields(review, ('first_context','second_context'))
        require(review['first_context'] != review['second_context'], 'review contexts not distinct')
    else:
        require(not ({'first_context','second_context'} & set(review)), 'same context cannot claim independent identities')
    for k in ('findings','corrections','unresolved'):
        texts(review[k], k, k != 'findings')
    require(not review['unresolved'], 'unresolved review errors')
    texts(candidate['limitations'], 'limitations')


def render(request, research, candidate, evidence, status):
    # Markdown/HTML from the same section tree; no model-provided markup is executed.
    sections = [('核心研判摘要', [j['id']+' '+j['statement']+'（'+j['confidence']+'）' for j in candidate['judgments']]),
                ('分析逻辑', [j['id']+' ← '+', '.join(j['method_ids']+j['hypothesis_ids']+j['supporting_evidence']) for j in candidate['judgments']]),
                ('研究契约', [k+': '+v for k,v in research['proposal'].items()]),
                ('分析方法与产物', [describe({k:v for k,v in m.items() if k!='artifact'}) for m in candidate['methods']]),
                ('假设与检验', [describe(h) for h in candidate['hypotheses']]),
                ('研判、依据与置信度', [describe(j) for j in candidate['judgments']]),
                ('缺口与补充', [describe(g) for g in candidate['gaps']]),
                ('反向审查及局限', [describe(candidate['review']), *candidate['limitations'], *research['gaps']])]
    used = used_evidence(candidate)
    sections.append(('未采用证据及理由', [i+' | '+d['reason'] for i,d in candidate['dispositions'].items() if d['status']=='unused']))
    sections.append(('原始证据索引', [i+' | '+evidence[i]['source']+' | '+str(evidence[i]['location'])+' | '+evidence[i]['quote'] for i in sorted(used)]))
    title = request['task']['objective']
    note = '验收状态：'+status+'；来源事实未独立核查；置信度为分析判断，不是事件概率。'
    def md_text(s):
        return re.sub(r'([\\\x60*_{}\[\]()<>#+.!|])', r'\\\1', s)
    md = '# '+md_text(title.replace('\n',' '))+'\n\n'+note+'\n'
    page = '<!doctype html><html lang="zh"><meta charset="utf-8"><title>'+html.escape(title)+'</title><style>body{max-width:900px;margin:3rem auto;padding:0 1rem;font:17px/1.7 system-ui;color:#263444}h1,h2{color:#214f75}section{border-top:1px solid #ddd}p{white-space:pre-wrap;overflow-wrap:anywhere}.logic{padding:1rem;background:#eef3f7;border-radius:8px}.logic ul{border-left:1px solid #8fa8bb;margin-left:1rem;padding-left:1.2rem}.logic li{margin:.5rem 0}table{border-collapse:collapse;width:100%;font-size:.9em}td,th{border:1px solid #ccd7df;padding:.4rem;text-align:left;vertical-align:top;overflow-wrap:anywhere}</style><main><h1>'+html.escape(title)+'</h1><p>'+html.escape(note)+'</p>'
    for name, rows in sections:
        md += '\n## '+name+'\n\n'+'\n\n'.join(md_text(x) for x in rows)+'\n'
        page += '<section><h2>'+html.escape(name)+'</h2>'
        if name == '分析逻辑':
            page += '<nav class="logic" aria-label="分析逻辑架构图"><strong>'+html.escape(research['proposal']['question'])+'</strong><ul>'
            for j in candidate['judgments']:
                page += '<li><a href="#'+j['id']+'">'+html.escape(j['id']+' '+j['statement'])+'</a><ul>'
                for ref in j['method_ids']+j['hypothesis_ids']+j['supporting_evidence']+j['contradicting_evidence']:
                    page += '<li>'+html.escape(ref)+'</li>'
                page += '</ul></li>'
            page += '</ul></nav>'
        elif name == '分析方法与产物':
            for method, row in zip(candidate['methods'], rows):
                page += '<p>'+html.escape(row)+'</p>'
                art = method['artifact']
                if art['format']=='text':
                    page += '<p>'+html.escape(art['text'])+'</p>'
                    md += '\n'+md_text(method['id']+': '+art['text'])+'\n'
                else:
                    columns, entries = art['columns'], art['rows']
                    page += '<table><thead><tr>'+''.join('<th>'+html.escape(c)+'</th>' for c in columns)+'</tr></thead><tbody>'
                    page += ''.join('<tr>'+''.join('<td>'+html.escape(c)+'</td>' for c in entry)+'</tr>' for entry in entries)+'</tbody></table>'
                    md += '\n**'+method['id']+'**\n\n| '+' | '.join(md_text(c.replace('\n',' ')) for c in columns)+' |\n| '+' | '.join('---' for _ in columns)+' |\n'
                    md += ''.join('| '+' | '.join(md_text(c.replace('\n',' ')) for c in entry)+' |\n' for entry in entries)
        elif name == '研判、依据与置信度':
            page += ''.join('<p id="'+j['id']+'">'+html.escape(row)+'</p>' for j,row in zip(candidate['judgments'],rows))
        else:
            page += ''.join('<p>'+html.escape(x)+'</p>' for x in rows)
        page += '</section>'
    return md.encode(), (page+'</main></html>').encode()


def describe(row):
    return '\n'.join(k+': '+(', '.join(v) if isinstance(v,list) else str(v)) for k,v in row.items())


def build(request, research, candidate, evidence):
    require(research['confirmed'], 'research contract not confirmed')
    validate_candidate(candidate, evidence)
    stage = 'passed' if candidate['review']['method']=='independent_context' else 'provisional'
    status = min((stage, request['input']['status']), key=QUALITY.index)
    md, page = render(request, research, candidate, evidence, status)
    audit = dict(status=status, analysis_status=stage, structural_status='passed', source_truth='unverified',
                 semantic_review='host_reported', evidence_count=len(evidence), referenced_count=len(used_evidence(candidate)),
                 disposition_count=len(candidate['dispositions']), markdown_hash=common.digest(md), html_hash=common.digest(page))
    return common.seal(dict(request=request, research=research, candidate=candidate, audit=audit)), md, page


def finish(project, run):
    request, research, evidence = context(project, run)
    _, work = paths(project, run)
    candidate = common.read_json(work / 'candidate.json')
    return publish_built(project, run, build(request, research, candidate, evidence))


def publish_built(project, run, built):
    """Publish an already built, validated artifact within the same execution."""
    final, work = paths(project, run)
    require(not final.exists(), 'published run immutable')
    result, md, page = built
    with tempfile.TemporaryDirectory(prefix='.publish-', dir=final.parent) as tmp:
        stage = Path(tmp) / 'result'
        stage.mkdir()
        common.write_json(stage / 'analysis.json', result)
        common.atomic(stage / 'analysis.md', md)
        common.atomic(stage / 'analysis.html', page)
        require(not final.exists(), 'run already published')
        stage.rename(final)
    # Clean only owned files, leave unexpected data visible.
    warnings=[]
    try:
        for name in ('request.json','research.json','candidate.json'):
            (work / name).unlink()
        work.rmdir()
    except OSError as exc:
        warnings.append(str(exc))
    return {'status':result['audit']['status'], 'output':str(final), 'warnings':warnings}


def verify(project, run):
    final, _ = paths(project, run)
    require({p.name for p in final.iterdir()} == FILES, 'publication files mismatch')
    result = common.read_json(final / 'analysis.json')
    body = common.unseal(result)
    common.fields(body, ('request','research','candidate','audit'), label='publication')
    evidence = request_input(project, run, body['request'])
    validate_research(body['research'], evidence)
    expected, md, page = build(body['request'], body['research'], body['candidate'], evidence)
    require(expected == result and common.read_bytes(final/'analysis.md') == md and common.read_bytes(final/'analysis.html') == page, 'publication content mismatch')
    return {'status': body['audit']['status'], 'output':str(final)}


def reuse(project, retrieve_run, synthesis_run, run, task, contract):
    checked = verify(project, run)
    final, _ = paths(project, run)
    body = common.unseal(common.read_json(final/'analysis.json'))
    snapshot, evidence = upstream(project, retrieve_run, synthesis_run)
    if increments.context(project, retrieve_run, evidence) != body['request'].get('increments', {}):
        return {'status':'not_applicable','reason':'increments_changed'}
    if information.verification_context(project, evidence, run=retrieve_run) != body['request'].get('verification', {}):
        return {'status':'not_applicable','reason':'verification_changed'}
    if task_config(task) != body['request']['task'] or contract_config(contract) != body['research']['proposal']:
        return {'status':'not_applicable','reason':'task_changed'}
    old = body['request']['input']
    if (snapshot['retrieve']['input_identity'] != old['retrieve']['input_identity']
            or snapshot['synthesis'] != old['synthesis'] or snapshot['status'] != old['status']):
        return {'status':'not_applicable','reason':'input_changed'}
    return checked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('prepare','focus','finish','verify','reuse'):
        p = sub.add_parser(name)
        p.add_argument('--project', required=True)
        p.add_argument('--run', required=True)
        if name in ('prepare','reuse'):
            p.add_argument('--retrieve-run', required=True)
            p.add_argument('--synthesis-run')
            p.add_argument('--task', required=True)
        if name == 'reuse':
            p.add_argument('--contract', required=True)
        if name == 'focus':
            p.add_argument('--expected-revision', type=int, required=True)
            change = p.add_mutually_exclusive_group(required=True)
            change.add_argument('--state')
            change.add_argument('--confirm', action='store_true')
    for name in ('record-verification', 'record-origin', 'verification'):
        p = sub.add_parser(name)
        p.add_argument('--project', required=True)
        p.add_argument('--run', required=True, help='Frozen catalog run')
        if name != 'verification': p.add_argument('--record', required=True)
    a = parser.parse_args()
    def operation():
        if a.command == 'record-verification':
            data = common.read_json(a.record)
            common.fields(data, ('evidence_id','status','supporting','contradicting','reason'), label='verification input')
            return information.record_verification(a.project, a.run, **data)
        if a.command == 'record-origin':
            data = common.read_json(a.record)
            common.fields(data, ('evidence_ids','origin_reference','reason'), label='origin input')
            return information.record_origin(a.project, a.run, **data)
        if a.command == 'verification':
            from selection import catalog
            _, _, evidence, _ = catalog(a.project, a.run)
            return information.verification_context(a.project, evidence)
        if a.command == 'focus':
            if a.confirm:
                return confirm(a.project,a.run,a.expected_revision)
            return write_research(a.project,a.run,common.read_json(a.state),a.expected_revision)
        if a.command in ('finish','verify'):
            return globals()[a.command](a.project,a.run)
        args = (a.project,a.retrieve_run,a.synthesis_run,a.run,common.read_json(a.task))
        if a.command == 'reuse':
            return reuse(*args,common.read_json(a.contract))
        return prepare(*args)
    return common.cli_result(operation)


if __name__ == '__main__':
    raise SystemExit(main())
