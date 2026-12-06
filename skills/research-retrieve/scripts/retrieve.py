"""One incremental execution path: plan -> submit host judgments -> finish.
First run is simply a plan with all cache misses.
"""
import argparse, re, tempfile, shutil
import json
from pathlib import Path
from common import (VERSION, PARSE_VERSIONS, COMPACT_DOCX_VERSION, RETRIEVE_VERSION, TAXONOMY_VERSION,
                    atomic, canonical, digest, decode, inventory, key, load_record, nonempty,
                    parser_backend, quarantine, read_json, save_record, source_name, supported_parse_version,
                    source_path, write_json, write_jsonl, file_digest, read_record, project_root, safe_path, seal, unseal, publication_files, run_paths, ensure_available, cli_result, fields, sequence, record_payload, read_bytes)
import ingest
import information
from validate import ATOM_VERSION,validate,validate_parse,number_candidates

def roots(project,run_id):
    p=project_root(project)
    root,lib=p/'sources',p/'library'
    if not root.is_dir(): raise ValueError('missing sources directory')
    for d in ('parsed','atoms','atom-revisions','quarantine'): safe_path(lib/d)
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


def preflight_adapters(provided,rows):
    if not isinstance(provided,dict): raise ValueError('adapter must be an object')
    by={r['source']:r for r in rows}
    if set(provided)-set(by): raise ValueError('adapter outside corpus')
    for src,adapter in provided.items():
        if parser_backend(src)!='docx': raise ValueError('visual adapter only supports DOCX')
        if not by[src]['source_hash']: raise ValueError('adapter source unreadable')
        if not isinstance(adapter,dict): raise ValueError('invalid visual adapter')


def parsed_path(lib,pk): return lib/'parsed'/(pk+'.json')
def read_parse(lib,j):
    doc,checksum=read_record(parsed_path(lib,j['parse_key']))
    if doc['source']!=j['source'] or doc['source_hash']!=j['source_hash'] or checksum!=j['parse_checksum']: raise ValueError('parsed record changed')
    # The plan freezes a fully validated parse checksum; no second structure scan.
    return doc

def prepare_parse(lib,row,source_file,adapter,metrics,*,retry_parse=False,compact_visuals=False):
    backend=parser_backend(row['source'])
    compact=compact_visuals and backend=='docx'
    version=COMPACT_DOCX_VERSION if compact else PARSE_VERSIONS[backend]
    selected=key([row['source'],row['source_hash'],version])
    path=parsed_path(lib,selected)
    prior=None
    corrupt=False
    if path.exists():
        try:
            prior,checksum=read_record(path)
            validate_parse(prior)
            if any(prior[k]!=row[k] for k in ('source','source_hash','size')) or prior['backend']!=backend or prior['parse_version']!=version: raise ValueError('parse identity mismatch')
        except (ValueError,KeyError,TypeError,AttributeError):
            corrupt=True
            prior=None
        if prior is not None:
            changed=adapter is not None and prior['adapter_hash']!=key(adapter)
            retry=retry_parse and prior['parse_status']!='parsed' and not (backend=='pdf-local' and prior['parse_status']=='partial')
            if not changed and not retry:
                metrics['parse_reused']+=1
                return selected,prior,checksum,None
    doc=(ingest.parse_document(source_file.read_bytes(),row['source'],adapter,compact_visuals=True)
         if compact else ingest.parse_document(source_file.read_bytes(),row['source'],adapter))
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
    version = ['atoms', ATOM_VERSION, TAXONOMY_VERSION]
    return key([j['parse_key'], j['parse_checksum'], *version, RETRIEVE_VERSION])


def evidence_path(lib, job):
    return lib / 'atoms' / (job['key'] + '.json')

def reusable(lib,j,doc,required,metrics):
    path=evidence_path(lib,j)
    if not path.exists(): return 'scan'
    try:
        bundle,checksum=read_record(path)
        full=validate(doc,bundle,parsed_checksum=j['parse_checksum'])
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


def plan(project,run_id,*,adapter_path=None,required='same_context',retry_parse=False,correct=(),compact_visuals=False):
    root,lib,final,out=roots(project,run_id)
    if required not in ('same_context','independent_context'): raise ValueError('invalid review requirement')
    provided=read_json(adapter_path) if adapter_path else {}
    ensure_available(project,run_id)
    if not (lib/'sources.json').exists() and (lib/'atoms').is_dir():
        migrate_identities(project)
    entries=list(read_inventory(root))
    rows=[row for row,_ in entries]
    if not rows: raise ValueError('empty corpus')
    preflight_adapters(provided,rows)
    captures=ingest.capture_receipts(lib/'web',rows)
    jobs=[]
    metrics=dict(inventory_passes=1,files_hashed=0,parsed=0,parse_reused=0,quarantined=0)
    # Validate every supplied visual adapter against its document before any cache write.
    staged={row['source']:prepare_parse(lib,row,path,provided[row['source']],metrics,retry_parse=retry_parse,compact_visuals=compact_visuals)
            for row,path in entries if row['source'] in provided}
    for row,source_file in entries:
        if source_file is None:
            jobs.append(dict(row,action='blocked',reason=row['error']))
            continue
        metrics['files_hashed']+=1
        prepared=staged.pop(row['source']) if row['source'] in staged else prepare_parse(lib,row,source_file,None,metrics,retry_parse=retry_parse,compact_visuals=compact_visuals)
        pk,doc,checksum=publish_parse(lib,prepared,metrics)
        j=dict(row,parse_key=pk,parse_checksum=checksum,parse_status=doc['parse_status'],backend=doc['backend'],parse_version=doc['parse_version'])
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
    p=dict(skill_version=VERSION,parse_versions={j['backend']:j['parse_version'] for j in jobs if 'backend' in j},retrieval_version=RETRIEVE_VERSION,taxonomy_version=TAXONOMY_VERSION,required_review=required,atom_version=ATOM_VERSION,inventory=rows,web_captures=captures,jobs=jobs,metrics=metrics)
    out.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.plan-',dir=out.parent) as tmp:
        staged=Path(tmp)
        save_record(staged/'plan.json',p)
        staged.rename(out)
    return p

def load_plan(out):
    return validate_plan(load_record(out/'plan.json'))

class RetrieveRulesChanged(ValueError):
    pass


def validate_plan(p, *, frozen=False):
    if p.get('atom_version') != ATOM_VERSION:
        raise ValueError('unsupported extraction plan: create a new atom run from the sources')
    fields(p, ('skill_version','parse_versions','retrieval_version','taxonomy_version','required_review',
               'inventory','web_captures','jobs','metrics','atom_version'), label='plan')
    for j in p['jobs']:
        fields(j, ('source','source_hash','size','action'),
               ('error','reason','parse_key','parse_checksum','parse_status','backend','parse_version',
                'key','record_checksum','validated_coverage','correction'), label='atom job')
    if p.get('skill_version')!=VERSION or any(not supported_parse_version(k,v) for k,v in p.get('parse_versions',{}).items()) or p.get('taxonomy_version')!=TAXONOMY_VERSION: raise ValueError('rules changed during run; new plan required')
    if p.get('retrieval_version') != RETRIEVE_VERSION and not (frozen and p.get('retrieval_version') == 'retrieve-7'):
        raise RetrieveRulesChanged('rules changed during run; new plan required')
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
    return bundle,receipt['coverage'],checksum

def commit(project,run_id,job_key,bundle,*,_plan=None,claim_links=None):
    root,lib,final,out=roots(project,run_id)
    # CLI submissions load the sealed plan. The single-writer application may
    # reuse the plan it just constructed or verified; finish still checks disk.
    p=load_plan(out) if _plan is None else _plan
    j=get_job(p,job_key)
    if final.exists(): raise ValueError('run finalized')
    if j['action']!='scan': raise ValueError('job not pending')
    # Only current document is read; other live files checked once at finish.
    if file_digest(source_path(root,j['source']))[0]!=j['source_hash']: raise ValueError('source changed; new plan required')
    receipt=out/(j['key']+'.json')
    if safe_path(receipt).exists():
        accepted,audit,_=accepted_submission(out,lib,j,run_id)
        if accepted!=information.identify(bundle,accepted): raise ValueError('job already accepted; use a new authorized correction run')
        return audit
    doc=read_parse(lib,j)
    path=evidence_path(lib,j)
    old,checksum=read_record(path) if path.exists() else (None,None)
    if claim_links and not j.get('correction'): raise ValueError('claim links require authorized correction')
    bundle=information.identify(bundle,old,claim_links)
    audit=validate(doc,bundle,parsed_checksum=j['parse_checksum'])
    if audit['status']=='blocked': raise ValueError(json.dumps(audit,ensure_ascii=False))
    if p['required_review']=='independent_context' and bundle['review_method']!='independent_context': raise ValueError('required independent review not met')
    record_checksum=digest(canonical(bundle))
    if old is not None:
        if old!=bundle:
            if checksum!=j.get('record_checksum'): raise ValueError('evidence record changed since plan')
            if not j.get('correction') and (p['required_review']!='independent_context' or old.get('review_method')=='independent_context'): raise ValueError('existing valid result differs; use explicitly authorized correction')
            if old.get('review_method')=='independent_context' and bundle['review_method']!='independent_context': raise ValueError('correction cannot downgrade independent review')
            previous = lib / 'atom-revisions' / (checksum.removeprefix('sha256:') + '.json')
            if safe_path(previous).exists():
                if read_record(previous)[1] != checksum:
                    raise ValueError('archived atom revision checksum mismatch')
            else:
                save_record(previous, old)
            write_json(path,{'payload':bundle,'checksum':record_checksum},overwrite=True)
    else:
        if j.get('record_checksum'): raise ValueError('evidence record removed since plan')
        write_json(path,{'payload':bundle,'checksum':record_checksum})
    payload={'run':run_id,'key':j['key'],'record_checksum':record_checksum,'coverage':audit}
    write_json(receipt,seal(payload))
    return audit

def finish(project,run_id,*,allow_partial=False,books=None):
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
    live={r['source']:r['source_hash'] for r in current}
    docs={}
    profiles=[]
    evidence={}
    issues=[]
    for j in p['jobs']:
        profile=dict(source=j['source'],action=j['action'])
        profiles.append(profile)
        try:
            if 'parse_key' not in j: raise ValueError(j.get('reason','source unreadable'))
            if j['source'] not in docs: docs[j['source']]=read_parse(lib,j)
            doc=docs[j['source']]
            if live.get(j['source'])!=j['source_hash']: raise ValueError('source no longer current')
            if j['action']=='blocked': raise ValueError(j.get('reason','blocked job'))
            if doc['parse_status']!='parsed': raise ValueError(str(doc['issues']))
            if j['action']=='reuse':
                bundle,checksum=read_record(evidence_path(lib,j))
                if checksum!=j['record_checksum']: raise ValueError('evidence record changed since plan')
                audit=j['validated_coverage']
            else:
                bundle,audit,checksum=accepted_submission(out,lib,j,run_id)
            if p['required_review']=='independent_context' and bundle.get('review_method')!='independent_context': raise ValueError('independent review pending')
            if audit['status']=='blocked': raise ValueError(str(audit['issues']))
            if any(e['id'] in evidence and evidence[e['id']]!=e for e in bundle['evidence']): raise ValueError('conflicting evidence ID')
            profile.update(status=audit['status'],coverage=audit)
            profile['record_checksum'] = checksum
            previous = j.get('record_checksum')
            if previous and previous != checksum:
                profile['supersedes_record_checksum'] = previous
            evidence.update((e['id'],e) for e in bundle['evidence'])
        except Exception as exc:
            profile.update(status='blocked',reason=str(exc))
            issues.append(j['source']+': '+str(exc))
    status='blocked' if issues else 'provisional' if any(x['status']=='provisional' for x in profiles) else 'passed'
    metrics=dict(p['metrics'],inventory_passes=2,files_hashed_at_finish=len(raw_assets),reused=sum(x['action']=='reuse' and x['status']!='blocked' for x in profiles),submitted=sum(x['action']=='scan' and x['status']!='blocked' for x in profiles))
    audit=dict(skill_version=VERSION,status=status,issues=issues,documents=len(current),chunks=sum(len(d['chunks']) for d in docs.values()),evidence_count=len(evidence),metrics=metrics,profiles=profiles,source_truth='unverified')
    audit['atom_version'] = ATOM_VERSION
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
        if audit['status']!='blocked' and all(information.IDENTITY_FIELDS <= e.keys() for e in evidence.values()):
            information.register_sources(lib,current,docs,books=books,captures=p['web_captures'])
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
    if audit.get('atom_version') != ATOM_VERSION:
        raise ValueError('unsupported extraction publication: expected an atom catalog')
    files=audit['files']
    if not isinstance(files,dict) or not {'plan.json','evidence.jsonl','report.html'}<=files.keys(): raise ValueError('missing publication files')
    if any(n not in ('plan.json','evidence.jsonl','report.html') and not re.fullmatch(r'attachments/[a-f0-9]{20}(?:\.[a-z0-9]{1,12})?',n) for n in files): raise ValueError('invalid publication path')
    captured={'plan.json':None,'evidence.jsonl':None}
    if files!=publication_files(final,captured=captured): raise ValueError('published file hash mismatch')
    plan=validate_plan(record_payload(decode(captured['plan.json'])), frozen=True)
    report=audit['report']; status=audit['status']
    if status not in ('passed','provisional','blocked') or report['report_status'] not in ('passed','blocked') or audit['source_truth']!='unverified': raise ValueError('invalid publication status')
    if status!=('blocked' if report['report_status']=='blocked' else report['retrieval_status']): raise ValueError('inconsistent upstream status')
    if plan['required_review']=='independent_context' and status!='passed': raise ValueError('strict publication is not passed')
    if plan['atom_version'] != audit.get('atom_version'): raise ValueError('audit/plan atom version mismatch')
    evidence={}
    for line in captured['evidence.jsonl'].splitlines():
        e=decode(line); eid=e['id']
        if not re.fullmatch(r'E[0-9a-f]{24}',eid) or eid in evidence: raise ValueError('invalid/duplicate evidence ID')
        evidence[eid]=e
    if type(audit['evidence_count']) is not int or type(report['evidence_count']) is not int or len(evidence)!=audit['evidence_count'] or len(evidence)!=report['evidence_count']: raise ValueError('evidence count mismatch')
    return plan,audit,evidence,digest(audit_bytes)

def verify_run(project,run_id):
    return read_publication(project,run_id)[1]


def migrate_identities(project):
    """Explicit one-time, restartable migration of accepted caches; never rewrite publications."""
    lib=project_root(project)/'library'
    pending=[]
    for path in sorted((lib/'atoms').glob('*.json')):
        bundle,checksum=read_record(path)
        if any(not information.IDENTITY_FIELDS <= e.keys() for e in bundle['evidence']):
            pending.append((path,bundle,checksum))
    if not pending:
        return {'migrated':0}
    if any((project_root(project)/'output').glob('.retrieve-*/plan.json')):
        raise ValueError('finish or resolve pending retrieval runs before identity migration')
    parsed={}
    for path in sorted((lib/'parsed').glob('*.json')):
        doc,checksum=read_record(path)
        parsed[checksum]=doc
    for path,bundle,checksum in pending:
        doc=parsed.get(bundle['parse_checksum'])
        if doc is None or validate(doc,bundle)['status']=='blocked':
            raise ValueError('cannot migrate unvalidated atom record: '+path.name)
        updated=information.identify(bundle,bundle)
        if validate(doc,updated)['status']=='blocked':
            raise ValueError('migrated atom validation failed: '+path.name)
        archive=lib/'atom-revisions'/(checksum.removeprefix('sha256:')+'.json')
        if archive.exists():
            if read_record(archive)[1]!=checksum: raise ValueError('archived atom revision checksum mismatch')
        else:
            save_record(archive,bundle)
        save_record(path,updated,overwrite=True)
    return {'migrated':len(pending)}

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--project',required=True)
    sub=p.add_subparsers(dest='cmd',required=True)
    sub.add_parser('migrate-identities')
    a=sub.add_parser('plan')
    a.add_argument('--run',required=True)
    a.add_argument('--adapter')
    a.add_argument('--require-independent',action='store_true')
    a.add_argument('--retry-parse',action='store_true')
    a.add_argument('--compact-visuals',action='store_true',help='Use the compact Word chart parse profile.')
    a.add_argument('--correct',action='append',default=[],metavar='EVIDENCE_KEY')
    for name in ('submit','numbers','finish','verify'):
        a=sub.add_parser(name)
        a.add_argument('--run',required=True)
        if name=='finish':
            a.add_argument('--allow-partial',action='store_true')
        elif name!='verify':
            a.add_argument('--key',required=True)
            a.add_argument('--result',required=True)
            if name=='submit': a.add_argument('--claim-links')
    a=p.parse_args()
    def operation():
        if a.cmd=='plan': r=plan(a.project,a.run,adapter_path=a.adapter,required='independent_context' if a.require_independent else 'same_context',retry_parse=a.retry_parse,correct=a.correct,compact_visuals=a.compact_visuals)
        elif a.cmd=='migrate-identities': r=migrate_identities(a.project)
        elif a.cmd=='submit': r=commit(a.project,a.run,a.key,read_json(a.result),claim_links=read_json(a.claim_links) if a.claim_links else None)
        elif a.cmd=='numbers':
            _,lib,_,out=roots(a.project,a.run)
            j=get_job(load_plan(out),a.key)
            doc=read_parse(lib,j)
            r=number_candidates(doc['chunks'],read_json(a.result)['evidence'],merge_ranges=doc['parse_version']!='docx-4')
        elif a.cmd=='finish': r=finish(a.project,a.run,allow_partial=a.allow_partial)
        elif a.cmd=='verify': r=verify_run(a.project,a.run)
        return r
    raise SystemExit(cli_result(operation))
if __name__=='__main__':main()
