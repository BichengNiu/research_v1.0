"""One incremental execution path: plan -> submit host judgments -> finish.
First run is simply a plan with all cache misses.
"""
import argparse, re, tempfile, shutil
import json
from pathlib import Path
from common import (VERSION, PARSE_VERSIONS, RETRIEVE_VERSION, TAXONOMY_VERSION,
                    atomic, canonical, digest, decode, inventory, key, load_record, nonempty,
                    parser_backend, quarantine, read_json, save_record, source_name,
                    source_path, write_json, write_jsonl, file_digest, read_record, project_root, safe_path, seal, unseal, publication_files, run_paths, ensure_available, cli_result, fields, sequence, record_payload, read_bytes)
import ingest
from validate import ATOM_VERSION,validate,validate_parse,number_candidates

def normalized_contract(c):
    keys=('subject','geography','period','dimensions','include','exclude','relation_policy','context_policy','dependency')
    if set(c)!=set(keys): raise ValueError('invalid topic contract fields')
    for k in keys:
        v=c[k]
        if k in ('dimensions','include','exclude'):
            if not isinstance(v,list) or not v or not all(nonempty(x) for x in v): raise ValueError('invalid topic '+k)
        elif not nonempty(v): raise ValueError('invalid topic '+k)
    if c['relation_policy']!='source_explicit' or c['context_policy']!='necessary_only': raise ValueError('invalid relevance policy')
    if c['dependency']!='document_local': raise ValueError('cross-document-dependent contract is unsupported; decompose to document-local questions or report blocked')
    return {k:sorted(set(x.strip() for x in c[k])) if isinstance(c[k],list) else c[k].strip() for k in keys}

def resolve(registry,requested):
    result=[]
    for q in requested:
        matches=[(k,v) for k,v in registry.items() if q==k or q in v.get('aliases',[])]
        if len(matches)!=1: raise ValueError('unregistered or ambiguous topic: '+q)
        name,v=matches[0]
        c=v['contract']
        h=digest(canonical(c))
        if not any(t['hash']==h for t in result): result.append(dict(name=name,contract=c,hash=h))
    if not result: raise ValueError('no topics')
    return result

def roots(project,run_id):
    p=project_root(project)
    root,lib=p/'sources',p/'library'
    if not root.is_dir(): raise ValueError('missing sources directory')
    for d in ('parsed','evidence','atoms','atom-revisions','quarantine'): safe_path(lib/d)
    final,work=run_paths(p,run_id,'retrieve')
    return root,lib,final,work

def read_inventory(root):
    # Freeze one streaming inventory; load bytes only for a cache miss.
    for p in inventory(root):
        src=source_name(root,p)
        try:
            path=source_path(root,src)
            h,size=file_digest(path)
            yield dict(source=src,source_hash=h,size=size),path
        except Exception as e:
            yield dict(source=src,source_hash=None,size=None,error=str(e)),None


def registered_topics(lib):
    registry=read_json(lib/'topics.json')
    if not isinstance(registry,dict): raise ValueError('invalid topic registry')
    for name,v in registry.items():
        if not nonempty(name): raise ValueError('invalid topic name')
        fields(v, ('contract',), ('aliases',), 'topic registry entry')
        if not all(nonempty(x) for x in sequence(v.get('aliases',[]),'aliases')): raise ValueError('invalid alias')
        v['contract']=normalized_contract(v['contract'])
    return registry


def current_topics(registry):
    return {digest(canonical(v['contract'])) for v in registry.values()}


def preflight_adapters(provided,rows):
    if not isinstance(provided,dict): raise ValueError('adapter must be an object')
    by={r['source']:r for r in rows}
    if set(provided)-set(by): raise ValueError('adapter outside corpus')
    for src,adapter in provided.items():
        if parser_backend(src)!='docx': raise ValueError('visual adapter only supports DOCX')
        if not by[src]['source_hash']: raise ValueError('adapter source unreadable')
        if not isinstance(adapter,dict): raise ValueError('invalid visual adapter')


def parsed_path(lib,pk): return lib/'parsed'/(pk+'.json')
def topic_path(lib,tk): return lib/'evidence'/(tk+'.json')
def read_parse(lib,j):
    doc,checksum=read_record(parsed_path(lib,j['parse_key']))
    if doc['source']!=j['source'] or doc['source_hash']!=j['source_hash'] or checksum!=j['parse_checksum']: raise ValueError('parsed record changed')
    # The plan freezes a fully validated parse checksum; no second structure scan.
    return doc

def prepare_parse(lib,row,source_file,adapter,metrics,*,retry_parse=False):
    backend=parser_backend(row['source'])
    selected=key([row['source'],row['source_hash'],PARSE_VERSIONS[backend]])
    path=parsed_path(lib,selected)
    prior=None
    corrupt=False
    if path.exists():
        try:
            prior,checksum=read_record(path)
            validate_parse(prior)
            if any(prior[k]!=row[k] for k in ('source','source_hash','size')) or prior['backend']!=backend: raise ValueError('parse identity mismatch')
        except (ValueError,KeyError,TypeError,AttributeError):
            corrupt=True
            prior=None
        if prior is not None:
            changed=adapter is not None and prior['adapter_hash']!=key(adapter)
            retry=retry_parse and prior['parse_status']!='parsed' and not (backend=='pdf-local' and prior['parse_status']=='partial')
            if not changed and not retry:
                metrics['parse_reused']+=1
                return selected,prior,checksum,None
    doc=ingest.parse_document(source_file.read_bytes(),row['source'],adapter)
    if doc['source_hash']!=row['source_hash'] or doc['size']!=row['size']: raise ValueError('source changed during parsing')
    if adapter is not None and doc['parse_status']=='failed': raise ValueError('invalid visual adapter or document: '+str(doc['issues']))
    validate_parse(doc)
    checksum=digest(canonical(doc))
    return selected,doc,checksum,'repair' if corrupt else 'write'


def publish_parse(lib,prepared,metrics):
    selected,doc,checksum,change=prepared
    if change is not None:
        path=parsed_path(lib,selected)
        if change=='repair':
            quarantine(path,lib)
            metrics['quarantined']+=1
        write_json(path,{'payload':doc,'checksum':checksum},overwrite=path.exists())
        metrics['parsed']+=1
    return selected,doc,checksum


def record_key(j):
    version = [j['topic_hash']] if 'topic_hash' in j else ['atoms', ATOM_VERSION, TAXONOMY_VERSION]
    return key([j['parse_key'], j['parse_checksum'], *version, RETRIEVE_VERSION])


def evidence_path(lib, job):
    if 'topic_hash' in job:
        return topic_path(lib, job['key'])
    return lib / 'atoms' / (job['key'] + '.json')

def reusable(lib,j,doc,required,metrics):
    path=evidence_path(lib,j)
    if not path.exists(): return 'scan'
    try:
        bundle,checksum=read_record(path)
        full=validate(doc,j.get('topic_hash'),bundle,parsed_checksum=j['parse_checksum'])
        if full['status']=='blocked':
            raise ValueError(str(full['issues']))
        j['record_checksum']=checksum
        if required=='independent_context' and bundle['review_method']!='independent_context': return 'scan'
        j['validated_coverage']=full
        return 'reuse'
    except (ValueError,KeyError,TypeError,AttributeError):
        quarantine(path,lib)
        metrics['quarantined']+=1
        return 'scan'


def plan(project,run_id,requested,adapter_path=None,required='same_context',*,retry_parse=False,correct=()):
    root,lib,final,out=roots(project,run_id)
    if required not in ('same_context','independent_context'): raise ValueError('invalid review requirement')
    atoms = requested is None
    topics = [] if atoms else resolve(registered_topics(lib), requested)
    scopes = [dict(topic='?????')] if atoms else [
        dict(topic=t['name'], topic_hash=t['hash']) for t in topics]
    provided=read_json(adapter_path) if adapter_path else {}
    ensure_available(project,run_id)
    entries=list(read_inventory(root))
    rows=[row for row,_ in entries]
    if not rows: raise ValueError('empty corpus')
    preflight_adapters(provided,rows)
    captures=ingest.capture_receipts(lib/'web',rows)
    jobs=[]
    metrics=dict(inventory_passes=1,files_hashed=0,parsed=0,parse_reused=0,quarantined=0)
    # Validate every supplied visual adapter against its document before any cache write.
    staged={row['source']:prepare_parse(lib,row,path,provided[row['source']],metrics,retry_parse=retry_parse)
            for row,path in entries if row['source'] in provided}
    for row,source_file in entries:
        if source_file is None:
            for scope in scopes: jobs.append(dict(row,**scope,action='blocked',reason=row['error']))
            continue
        metrics['files_hashed']+=1
        prepared=staged.pop(row['source']) if row['source'] in staged else prepare_parse(lib,row,source_file,None,metrics,retry_parse=retry_parse)
        pk,doc,checksum=publish_parse(lib,prepared,metrics)
        for scope in scopes:
            j=dict(row,**scope,parse_key=pk,parse_checksum=checksum,parse_status=doc['parse_status'],backend=doc['backend'],parse_version=doc['parse_version'])
            j['key']=record_key(j)
            j['action']=reusable(lib,j,doc,required,metrics) if doc['parse_status']=='parsed' else 'blocked'
            if j['action']=='blocked': j['reason']='; '.join(doc['issues'])
            jobs.append(j)
    corrections=set(correct)
    if corrections-{j.get('key') for j in jobs if j['action'] in ('reuse','scan') and 'record_checksum' in j}: raise ValueError('unknown or non-correctable evidence key')
    for j in jobs:
        if j.get('key') in corrections:
            j['action']='scan'
            j['correction']=True
            j.pop('validated_coverage',None)
    p=dict(skill_version=VERSION,parse_versions={j['backend']:j['parse_version'] for j in jobs if 'backend' in j},retrieval_version=RETRIEVE_VERSION,taxonomy_version=TAXONOMY_VERSION,required_review=required,topics=topics,inventory=rows,web_captures=captures,jobs=jobs,metrics=metrics)
    if atoms: p['atom_version'] = ATOM_VERSION
    out.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.plan-',dir=out.parent) as tmp:
        staged=Path(tmp)
        save_record(staged/'plan.json',p)
        staged.rename(out)
    return p

def load_plan(out):
    return validate_plan(load_record(out/'plan.json'))

def validate_plan(p):
    fields(p, ('skill_version','parse_versions','retrieval_version','taxonomy_version','required_review','topics','inventory','web_captures','jobs','metrics'), ('atom_version',), label='plan')
    atoms = 'atom_version' in p
    if atoms and (p['atom_version'] != ATOM_VERSION or p['topics']):
        raise ValueError('invalid atom extraction plan')
    if not atoms and not p['topics']:
        raise ValueError('missing topic contract')
    if any(('topic_hash' in job) == atoms for job in p['jobs']):
        raise ValueError('job scope does not match extraction mode')
    if p.get('skill_version')!=VERSION or any(PARSE_VERSIONS.get(k)!=v for k,v in p.get('parse_versions',{}).items()) or p.get('retrieval_version')!=RETRIEVE_VERSION or p.get('taxonomy_version')!=TAXONOMY_VERSION: raise ValueError('rules changed during run; new plan required')
    if p['required_review'] not in ('same_context','independent_context'): raise ValueError('invalid review requirement')
    if any(j.get('action') not in ('reuse','scan','blocked') for j in p['jobs']): raise ValueError('invalid job action')
    return p

def get_job(p,job_key):
    matches=[j for j in p['jobs'] if j.get('key')==job_key]
    if len(matches)!=1: raise ValueError('unknown/ambiguous job')
    j=matches[0]
    if j['key']!=record_key(j): raise ValueError('job identity mismatch')
    return j

def accepted_submission(out,lib,j,run_id):
    """A sealed receipt and its exact cache record are the completed scan identity."""
    receipt=unseal(read_json(out/(j['key']+'.json')))
    fields(receipt,('run','key','record_checksum','coverage'),label='acceptance receipt')
    if receipt['run']!=run_id or receipt['key']!=j['key']: raise ValueError('acceptance receipt belongs to another run/job')
    bundle,checksum=read_record(evidence_path(lib,j))
    if checksum!=receipt['record_checksum']: raise ValueError('submitted evidence changed since acceptance')
    return bundle,receipt['coverage']

def commit(project,run_id,job_key,bundle):
    root,lib,final,out=roots(project,run_id)
    p=load_plan(out)
    j=get_job(p,job_key)
    if final.exists(): raise ValueError('run finalized')
    if j['action']!='scan': raise ValueError('job not pending')
    if 'topic_hash' in j and j['topic_hash'] not in current_topics(registered_topics(lib)): raise ValueError('topic no longer current; new plan required')
    # Only current document is read; other live files checked once at finish.
    if file_digest(source_path(root,j['source']))[0]!=j['source_hash']: raise ValueError('source changed; new plan required')
    receipt=out/(j['key']+'.json')
    if safe_path(receipt).exists():
        accepted,audit=accepted_submission(out,lib,j,run_id)
        if accepted!=bundle: raise ValueError('job already accepted; use a new authorized correction run')
        return audit
    doc=read_parse(lib,j)
    audit=validate(doc,j.get('topic_hash'),bundle,parsed_checksum=j['parse_checksum'])
    if audit['status']=='blocked': raise ValueError(json.dumps(audit,ensure_ascii=False))
    if p['required_review']=='independent_context' and bundle['review_method']!='independent_context': raise ValueError('required independent review not met')
    path=evidence_path(lib,j)
    if path.exists():
        old,checksum=read_record(path)
        if old!=bundle:
            if checksum!=j.get('record_checksum'): raise ValueError('evidence record changed since plan')
            if not j.get('correction') and (p['required_review']!='independent_context' or old.get('review_method')=='independent_context'): raise ValueError('existing valid result differs; use explicitly authorized correction')
            if old.get('review_method')=='independent_context' and bundle['review_method']!='independent_context': raise ValueError('correction cannot downgrade independent review')
            if 'atom_version' in p:
                previous = lib / 'atom-revisions' / (checksum.removeprefix('sha256:') + '.json')
                if safe_path(previous).exists():
                    if read_record(previous)[1] != checksum:
                        raise ValueError('archived atom revision checksum mismatch')
                else:
                    save_record(previous, old)
            write_json(path,{'payload':bundle,'checksum':digest(canonical(bundle))},overwrite=True)
    else:
        if j.get('record_checksum'): raise ValueError('evidence record removed since plan')
        save_record(path,bundle)
    payload={'run':run_id,'key':j['key'],'record_checksum':digest(canonical(bundle)),'coverage':audit}
    write_json(receipt,seal(payload))
    return audit

def finish(project,run_id,*,allow_partial=False):
    root,lib,final,out=roots(project,run_id)
    if final.exists(): raise ValueError('run already finalized; create new run')
    p=load_plan(out)
    current=[]
    raw_assets={}
    for row,raw in read_inventory(root):
        current.append(row)
        if raw is not None: raw_assets[row['source']]=raw
    if ingest.capture_receipts(lib/'web',current)!=p['web_captures']: raise ValueError('web capture changed since plan; create new plan')
    if current!=p['inventory']: raise ValueError('live corpus changed since plan; create new plan')
    active = set() if 'atom_version' in p else current_topics(registered_topics(lib))
    live={r['source']:r['source_hash'] for r in current}
    docs={}
    profiles=[]
    evidence={}
    issues=[]
    for j in p['jobs']:
        profile=dict(source=j['source'],topic=j['topic'],action=j['action'])
        profiles.append(profile)
        try:
            if 'parse_key' not in j: raise ValueError(j.get('reason','source unreadable'))
            if j['source'] not in docs: docs[j['source']]=read_parse(lib,j)
            doc=docs[j['source']]
            if live.get(j['source'])!=j['source_hash'] or ('topic_hash' in j and j['topic_hash'] not in active): raise ValueError('topic or source no longer current')
            if j['action']=='blocked': raise ValueError(j.get('reason','blocked job'))
            if doc['parse_status']!='parsed': raise ValueError(str(doc['issues']))
            if j['action']=='reuse':
                bundle,checksum=read_record(evidence_path(lib,j))
                if checksum!=j['record_checksum']: raise ValueError('evidence record changed since plan')
                audit=j['validated_coverage']
            else:
                bundle,audit=accepted_submission(out,lib,j,run_id)
            if p['required_review']=='independent_context' and bundle.get('review_method')!='independent_context': raise ValueError('independent review pending')
            if audit['status']=='blocked': raise ValueError(str(audit['issues']))
            if any(e['id'] in evidence and evidence[e['id']]!=e for e in bundle['evidence']): raise ValueError('conflicting evidence ID')
            profile.update(status=audit['status'],coverage=audit)
            if 'atom_version' in p:
                record_hash = digest(canonical(bundle))
                profile['record_checksum'] = record_hash
                previous = j.get('record_checksum')
                if previous and previous != record_hash:
                    profile['supersedes_record_checksum'] = previous
            evidence.update((e['id'],e) for e in bundle['evidence'])
        except Exception as exc:
            profile.update(status='blocked',reason=str(exc))
            issues.append(j['source']+' / '+j['topic']+': '+str(exc))
    status='blocked' if issues else 'provisional' if any(x['status']=='provisional' for x in profiles) else 'passed'
    metrics=dict(p['metrics'],inventory_passes=2,files_hashed_at_finish=len(raw_assets),reused=sum(x['action']=='reuse' and x['status']!='blocked' for x in profiles),submitted=sum(x['action']=='scan' and x['status']!='blocked' for x in profiles))
    audit=dict(skill_version=VERSION,status=status,issues=issues,documents=len(current),chunks=sum(len(d['chunks']) for d in docs.values()),evidence_count=len(evidence),metrics=metrics,profiles=profiles,topics=p['topics'],source_truth='unverified')
    if 'atom_version' in p: audit['atom_version'] = p['atom_version']
    if status=='blocked' and (not allow_partial or p['required_review']=='independent_context'):
        # Do not finalize an unfinished run or spend time rendering a partial report.
        return audit
    from report import render
    # Render in temporary staging so a failed structure check cannot publish attachments.
    with tempfile.TemporaryDirectory(prefix='.retrieve-',dir=out.parent) as tmp:
        staged=Path(tmp)
        report_html,report_audit=render(docs,list(evidence.values()),raw_assets,audit,output_dir=staged,source_hashes=live)
        audit['report']=report_audit
        if report_audit['report_status']=='blocked':
            audit['status']='blocked'
            if not allow_partial or p['required_review']=='independent_context': return audit
        shutil.copyfile(out/'plan.json',staged/'plan.json')
        write_jsonl(staged/'evidence.jsonl',evidence.values())
        atomic(staged/'report.html',report_html.encode('utf-8'))
        audit['files']=publication_files(staged)
        write_json(staged/'audit.json',seal(audit))
        if final.exists(): raise ValueError('output already exists')
        staged.rename(final)
    try:
        for j in p['jobs']:
            if 'key' in j: (out/(j['key']+'.json')).unlink(missing_ok=True)
        (out/'plan.json').unlink()
        out.rmdir()
    except OSError as exc: audit['cleanup_warning']=str(exc)
    return audit

def read_publication(project,run_id,*,allow_selection=True):
    final,_=run_paths(project,run_id,'retrieve')
    audit_bytes=read_bytes(final/'audit.json')
    audit=unseal(decode(audit_bytes))
    if audit.get('skill_version')!=VERSION: raise ValueError('unsupported Retrieve version')
    if audit.get('selection_version'):
        if not allow_selection: raise ValueError('expected a source catalog, found a research selection')
        from selection import read_selection
        return read_selection(project, run_id, final, audit, audit_bytes)
    files=audit['files']
    if not isinstance(files,dict) or not {'plan.json','evidence.jsonl','report.html'}<=files.keys(): raise ValueError('missing publication files')
    if any(n not in ('plan.json','evidence.jsonl','report.html') and not re.fullmatch(r'attachments/[a-f0-9]{20}(?:\.[a-z0-9]{1,12})?',n) for n in files): raise ValueError('invalid publication path')
    captured={'plan.json':None,'evidence.jsonl':None}
    if files!=publication_files(final,captured=captured): raise ValueError('published file hash mismatch')
    plan=validate_plan(record_payload(decode(captured['plan.json'])))
    report=audit['report']; status=audit['status']
    if status not in ('passed','provisional','blocked') or report['report_status'] not in ('passed','blocked') or audit['source_truth']!='unverified': raise ValueError('invalid publication status')
    if status!=('blocked' if report['report_status']=='blocked' else report['retrieval_status']): raise ValueError('inconsistent upstream status')
    if plan['required_review']=='independent_context' and status!='passed': raise ValueError('strict publication is not passed')
    if plan.get('atom_version') != audit.get('atom_version') or plan['topics']!=audit['topics']: raise ValueError('audit/plan topic mismatch')
    evidence={}
    for line in captured['evidence.jsonl'].splitlines():
        e=decode(line); eid=e['id']
        if not re.fullmatch(r'E[0-9a-f]{24}',eid) or eid in evidence: raise ValueError('invalid/duplicate evidence ID')
        evidence[eid]=e
    if type(audit['evidence_count']) is not int or type(report['evidence_count']) is not int or len(evidence)!=audit['evidence_count'] or len(evidence)!=report['evidence_count']: raise ValueError('evidence count mismatch')
    return plan,audit,evidence,digest(audit_bytes)

def verify_run(project,run_id):
    return read_publication(project,run_id)[1]

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--project',required=True)
    sub=p.add_subparsers(dest='cmd',required=True)
    a=sub.add_parser('plan')
    a.add_argument('--run',required=True)
    mode = a.add_mutually_exclusive_group()
    mode.add_argument('--topic',action='append',help='legacy topic-scoped plan')
    mode.add_argument('--atoms',action='store_true',help='extract all substantive claims (default)')
    a.add_argument('--adapter')
    a.add_argument('--require-independent',action='store_true')
    a.add_argument('--retry-parse',action='store_true')
    a.add_argument('--correct',action='append',default=[],metavar='EVIDENCE_KEY')
    for name in ('submit','numbers','finish','verify'):
        a=sub.add_parser(name)
        a.add_argument('--run',required=True)
        if name=='finish':
            a.add_argument('--allow-partial',action='store_true')
        elif name!='verify':
            a.add_argument('--key',required=True)
            a.add_argument('--result',required=True)
    a=p.parse_args()
    def operation():
        if a.cmd=='plan': r=plan(a.project,a.run,a.topic,a.adapter,'independent_context' if a.require_independent else 'same_context',retry_parse=a.retry_parse,correct=a.correct)
        elif a.cmd=='submit': r=commit(a.project,a.run,a.key,read_json(a.result))
        elif a.cmd=='numbers':
            _,lib,_,out=roots(a.project,a.run)
            j=get_job(load_plan(out),a.key)
            r=number_candidates(read_parse(lib,j)['chunks'],read_json(a.result)['evidence'])
        elif a.cmd=='finish': r=finish(a.project,a.run,allow_partial=a.allow_partial)
        elif a.cmd=='verify': r=verify_run(a.project,a.run)
        return r
    raise SystemExit(cli_result(operation))
if __name__=='__main__':main()
