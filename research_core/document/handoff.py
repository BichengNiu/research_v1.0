"""Document handoff: the upstream snapshot, task preparation, finish and exact reuse."""
import tempfile
from pathlib import Path

from research_core import increments
from research_core import information
from research_core.common import VERSION as RETRIEVE_SKILL_VERSION, canonical, decode, digest, ensure_available, fields, load_record, nonempty, read_bytes, read_json, run_paths, safe_path, save_record, seal as sealed, unseal, write_json
from research_core.retrieve import read_publication
from research_core.document.syntax import METHODS, SCHEMA, VERSION, parse_document, require, strings
from research_core.document.claims import validate_review
from research_core.document.review import REVIEW_DISCLOSURE, REVIEW_PREFIX, review_positions
from research_core.document.publication import render_publication
from research_core.document.validate import validate_candidate


def upstream(project, run):
    """Check the current producer's sealed publication; do not repeat semantic validation."""
    return snapshot_from_publication(run, read_publication(project,run))


def snapshot_from_publication(run, verified):
    """Build the synthesis input from a publication verified in this execution."""
    plan,audit,evidence,audit_hash=verified
    if not plan.get('selection'):
        raise ValueError('prepare a research selection from this atom catalog first')
    files=audit['files']; status=audit['status']; report=audit['report']; selection=plan['selection']
    # Semantic input identity: exclude execution action, cache metrics and run ID.
    identity={'inventory':plan['inventory'],'objective':selection['objective'],'evidence_hash':files['evidence.jsonl'],
              'jobs':[{k:j[k] for k in ('source','parse_checksum') if k in j} for j in plan['jobs']],
              'profiles':[{k:v for k,v in p.items() if k!='action'} for p in audit['profiles']],
              'status':status,'report_status':report['report_status'],'issues':audit['issues'],'report_issues':report['issues']}
    identity['selection'] = {k: v for k, v in selection.items() if k != 'review_receipts'}
    snapshot={'retrieve_run':run,'retrieve_version':RETRIEVE_SKILL_VERSION,
              'plan_hash':files['plan.json'],'audit_hash':audit_hash,
              'evidence_hash':files['evidence.jsonl'],'evidence_count':len(evidence),'input_identity':digest(canonical(identity)),
              'retrieval_status':status,'report_status':report['report_status'],'source_truth':'unverified',
              'objective':selection['objective'],'issues':audit['issues'],'report_issues':report['issues'],'web_captures':plan['web_captures']}
    confirmed={j['source']:j['confirmation']['confirmed_issues'] for j in plan['jobs'] if 'confirmation' in j}
    if confirmed:
        snapshot['confirmed_issues']=confirmed
    return snapshot,evidence


def task_config(task):
    fields(task, ('objective', 'language', 'scope_confirmation', 'methods'), label='task')
    require(all(nonempty(task[k]) for k in ('objective','language','scope_confirmation')), 'missing task requirement')
    methods = strings(task['methods'], 'methods')
    require(set(methods) <= METHODS, 'unknown synthesis method')
    return task


def prepare(project, retrieve_run, run, task):
    snapshot, evidence = upstream(project, retrieve_run)
    return prepare_snapshot(project, run, task, snapshot, verification=information.verification_context(project, evidence, run=retrieve_run),
                            increment_context=increments.context(project, retrieve_run, evidence))


def prepare_snapshot(project, run, task, snapshot, *, verification=None, increment_context=None, source_context=None):
    """Internal handoff from an already verified snapshot in the same execution."""
    final, work = run_paths(project, run, 'synthesize')
    ensure_available(project,run)
    task = task_config(task)
    request = {'schema_version': SCHEMA, 'skill_version': VERSION, 'run': run,
               'input': snapshot, 'task': task}
    if verification:
        request['verification'] = verification
    if increment_context:
        request['increments'] = increment_context
    if source_context:
        request['source_context'] = source_context
    with tempfile.TemporaryDirectory(prefix='.prepare-', dir=work.parent) as tmp:
        prepared = Path(tmp) / 'request'
        prepared.mkdir()
        save_record(prepared / 'request.json', request)
        require(not work.exists() and not final.exists(), 'run already exists')
        prepared.rename(work)
    return {'status': 'prepared', 'work': str(work), 'input': snapshot, 'task': task}


def validate_source_context(context, evidence):
    require(isinstance(context, dict) and set(context) <= {row['source'] for row in evidence.values()},
            'invalid source context')
    for source, metadata in context.items():
        require(isinstance(metadata, dict) and metadata
                and set(metadata) <= {'title', 'author', 'publisher', 'date'}, 'invalid source metadata: ' + source)
        for record in metadata.values():
            fields(record, ('value', 'quote'), label='source context')
            require(nonempty(record['value']) and nonempty(record['quote']), 'empty source context')


def duplicate_notices_markdown(record):
    fields(record, ('notes',), label='duplicate notices')
    notices = strings(record['notes'], 'duplicate notices', allow_empty=True)
    return ('# 疑似重复清单\n\n' +
            ('\n\n'.join(f'## {index}\n\n{note}' for index, note in enumerate(notices, 1))
             if notices else '无疑似重复。') + '\n').encode('utf-8')


def finish(project, run):
    final, work = run_paths(project, run, 'synthesize')
    require(not final.exists() and work.is_dir(), 'missing prepared run or already finalized')
    request = load_record(work / 'request.json')
    require(request.get('schema_version') == SCHEMA and request.get('skill_version') == VERSION and request.get('run') == run, 'unsupported/mismatched prepared run')
    task = task_config(request['task'])
    snapshot, evidence = upstream(project, request['input']['retrieve_run'])
    require(snapshot == request['input'], 'upstream changed since prepare; create new run')
    information.validate_context(request.get('verification', {}), evidence)
    validate_source_context(request.get('source_context', {}), evidence)
    if request.get('increments') and request['increments'] != increments.context(project, request['input']['retrieve_run'], evidence):
        raise ValueError('frozen increment context changed')
    candidate = read_json(work / 'candidate.json')
    markdown = read_bytes(work / 'candidate.md').decode('utf-8')
    document = parse_document(markdown, zh=task['language'].lower().startswith('zh'))
    stats = validate_candidate(candidate, document, evidence, task, finalizing=True)
    synthesis_status = 'passed' if candidate['review']['method'] == 'independent_context' else 'provisional'
    status = min((snapshot['retrieval_status'], synthesis_status), key=('blocked', 'provisional', 'passed').index)
    positions = review_positions(Path(project) / 'checkpoints' / run / 'large', document, task)
    md, page, publication = render_publication(candidate, document, evidence, task, snapshot, review_positions=positions)
    output = md.encode('utf-8')
    page = page.encode('utf-8')
    usage_path = work / 'usage.json'
    usage = load_record(usage_path) if usage_path.is_file() else {}
    notice_path = Path(project) / 'checkpoints' / run / 'large' / 'numeric-duplicate-notices.json'
    draft_notice_path = work / 'duplicate-notices.md'
    duplicate_markdown = None
    if notice_path.is_file() or draft_notice_path.is_file():
        duplicate_markdown = duplicate_notices_markdown(load_record(notice_path))
        require(read_bytes(draft_notice_path) == duplicate_markdown, 'draft duplicate checklist mismatch')
    result = {**request, **{k: candidate[k] for k in ('abstract','units','dispositions','paragraphs','review','limitations')},
              'review_disclosure': REVIEW_DISCLOSURE, 'publication': publication, 'audit': {'status': status, 'synthesis_status': synthesis_status,
              'structural_status': 'passed', 'semantic_review': 'host_reported', 'source_truth': 'unverified',
              **stats, **usage, 'markdown_hash': digest(output), 'html_hash': digest(page)}}
    if duplicate_markdown is not None:
        result['audit']['duplicate_notices_hash'] = digest(duplicate_markdown)
    # Single writer. Publish all three files together by renaming a new directory on the same filesystem.
    with tempfile.TemporaryDirectory(prefix='.publish-', dir=final.parent) as tmp:
        publish = Path(tmp) / 'result'
        publish.mkdir()
        (publish / 'synthesis.md').write_bytes(output)
        (publish / 'synthesis.html').write_bytes(page)
        if duplicate_markdown is not None:
            (publish / 'duplicate-notices.md').write_bytes(duplicate_markdown)
        write_json(publish / 'synthesis.json', sealed(result))
        require(not final.exists(), 'output already exists')
        publish.rename(final)
    # Keep non-final working records only on failure. Never delete arbitrary user files.
    cleanup_errors = []
    cleanup_names = ['request.json', 'candidate.json', 'candidate.md', 'usage.json']
    if duplicate_markdown is not None:
        cleanup_names.append('duplicate-notices.md')
    for name in cleanup_names:
        try:
            (work / name).unlink()
        except OSError as exc:
            cleanup_errors.append(str(exc))
    try:
        work.rmdir()
    except OSError as exc:
        cleanup_errors.append(str(exc))
    return {'status': status, 'output': str(final), **result['audit'], 'cleanup_warnings': cleanup_errors}


def reuse(project, retrieve_run, run, task):
    """Check one existing publication against the requested snapshot; never write or relabel it."""
    return _reuse(project, retrieve_run, run, task)


def _reuse(project, retrieve_run, run, task, *, verified=None, historical=False):
    folder, _ = run_paths(project, run, 'synthesize')
    result = unseal(decode(read_bytes(folder / 'synthesis.json')))
    require(result.get('schema_version') == SCHEMA and result.get('skill_version') == VERSION and result.get('run') == run, 'unsupported/mismatched published run')
    expected = {'synthesis.json', 'synthesis.md', 'synthesis.html'}
    if 'duplicate_notices_hash' in result['audit']:
        expected.add('duplicate-notices.md')
    require({p.name for p in folder.iterdir()} == expected, 'unexpected/missing publication files')
    for entry in folder.iterdir(): require(safe_path(entry).is_file(), 'invalid publication file')
    original = result['input']['retrieve_run']
    origin_snapshot,evidence = verified if verified is not None and original == retrieve_run else upstream(project,original)
    require(origin_snapshot==result['input'], 'original upstream changed')
    fields(result, ('schema_version','skill_version','run','input','task','abstract','units','dispositions','paragraphs','review','limitations','publication','audit'), ('verification','increments','source_context','review_disclosure'), label='publication')
    information.validate_context(result.get('verification', {}), evidence)
    validate_source_context(result.get('source_context', {}), evidence)
    if result.get('increments') and result['increments'] != increments.context(project, original, evidence):
        raise ValueError('frozen increment context changed')
    require(isinstance(result['dispositions'],dict) and set(result['dispositions'])==set(evidence), 'published disposition coverage mismatch')
    audit = result['audit']
    validate_review(result['review'])
    if 'review_disclosure' in result:
        require(result['review_disclosure'] == REVIEW_DISCLOSURE, 'unsupported review disclosure format')
        require(result['review']['unresolved'] == [text.removeprefix(REVIEW_PREFIX) for text in result['limitations']
                                                   if text.startswith(REVIEW_PREFIX)],
                'unresolved semantic review does not match current body disclosures')
    else:
        # Earlier publications disclosed open findings only in limitations and kept review.unresolved empty.
        require(result['review']['unresolved'] == [], 'legacy publication with unresolved semantic review')
    review = result['review']['method']
    stage = 'passed' if review == 'independent_context' else 'provisional'
    status = min((origin_snapshot['retrieval_status'], stage), key=('blocked','provisional','passed').index)
    require(audit.get('status') == status and audit.get('synthesis_status') == stage and audit.get('structural_status') == 'passed' and audit.get('source_truth') == 'unverified', 'invalid published audit')
    for name, field in (('synthesis.md','markdown_hash'), ('synthesis.html','html_hash')):
        require(digest(read_bytes(folder / name)) == audit[field], 'published output hash mismatch: ' + name)
    if 'duplicate_notices_hash' in audit:
        require(digest(read_bytes(folder / 'duplicate-notices.md')) == audit['duplicate_notices_hash'],
                'published output hash mismatch: duplicate-notices.md')
    task=task_config(task)
    snapshot=origin_snapshot if original==retrieve_run else (verified[0] if verified is not None else upstream(project,retrieve_run)[0])
    if task != result['task']: return {'status':'not_applicable','reason':'task_changed','run':run}
    if snapshot['input_identity']!=result['input']['input_identity']: return {'status':'not_applicable','reason':'input_changed','run':run}
    if not historical and information.verification_context(project, evidence, run=retrieve_run) != result.get('verification', {}):
        return {'status':'not_applicable','reason':'verification_changed','run':run}
    if not historical and increments.context(project, retrieve_run, evidence) != result.get('increments', {}):
        return {'status':'not_applicable','reason':'increments_changed','run':run}
    return {'status': status, 'run': run, 'retrieve_run': original, 'requested_retrieve_run':retrieve_run,'requested_web_captures':snapshot['web_captures'],'output': str(folder)}
