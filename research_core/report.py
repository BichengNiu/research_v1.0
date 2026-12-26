"""One report renderer consuming validated records."""
import base64, html, mimetypes, re, zipfile, shutil, json
from collections import defaultdict, Counter
from pathlib import Path
from html.parser import HTMLParser
from research_core.common import (TAXONOMY_VERSION, atomic, digest, figure_value, file_digest, institution_label, period_key,
                    unit_doubt, unit_notice, visual_location)
from research_core.validate import locate, TAXONOMY

def esc(v): return html.escape('未注明' if v is None else str(v), quote=True).replace('\r','&#13;')
def data_uri(b,mime): return 'data:'+mime+';base64,'+base64.b64encode(b).decode('ascii')
def paint(t,spans,targets=None):
    """Render disjoint intervals; never nest overlapping marks or alter text."""
    targets=targets or {}
    cuts=sorted({0,len(t)}|{p for a,b,_,_ in spans for p in (a,b)}|set(targets))
    out=[]
    events=defaultdict(Counter)
    for a,b,role,eid in spans:
        events[a][role,eid]+=1
        events[b][role,eid]-=1
    active=Counter()
    for a,b in zip(cuts,cuts[1:]):
        active.update(events[a])
        active=+active
        for eid in targets.get(a,[]):out.append(f'<span class="source-anchor" id="src-{esc(eid)}"></span>')
        if not active:
            out.append(esc(t[a:b]))
            continue
        roles=' '.join(sorted({r for r,_ in active}))
        ids=' '.join(sorted({i for _,i in active}))
        out.append(f'<mark class="{roles}" data-ids="{esc(ids)}" data-pairs="{esc(json.dumps(sorted(active)))}" title="{esc(ids)}">{esc(t[a:b])}</mark>')
    return ''.join(out)


def appendix_layout(file,spanmap):
    """All cited and relation-anchor blocks, plus their local heading.
    Unmatched blocks remain in the library and original files. Transcribed
    images sit at their reading position and share their section heading;
    never carry a heading across document boundaries.
    """
    headings={c['chunk_id'] for c in file['chunks'] if c['kind']=='heading'}
    hits=set()
    context=set()
    active=None
    for c in file['chunks']:
        cid=c['chunk_id']
        if spanmap.get(cid):
            hits.add(cid)
        if cid in headings:active=cid
        if cid in hits and active is not None and active!=cid:context.add(active)
    return headings,hits,context

class Inspect(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids=set()
        self.links=[]
        self.texts={}
        self.current=None
        self.marks=set()
        self.assets={}
        self.duplicate_ids=[]
        self.mark_rows=defaultdict(list)
        self.mark=None
        self.return_links=0
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        id=a.get('id')
        if id:
            if id in self.ids:self.duplicate_ids.append(id)
            self.ids.add(id)
        if tag=='a' and a.get('href','').startswith('#'): self.links.append(a['href'][1:])
        if tag=='a' and a.get('data-return-index')=='1' and a.get('href')=='#knowledge':self.return_links+=1
        if tag=='div' and 'data-chunk' in a:
            self.current=a['data-chunk']
            self.texts[self.current]=''
        if tag=='mark':
            ids=a.get('data-ids','').split()
            self.marks.update(ids)
            self.mark=(json.loads(a['data-pairs']),self.current,len(self.texts.get(self.current,'')))
        if 'data-asset' in a:self.assets[a['data-asset']]=a.get('href',a.get('src'))
    def handle_endtag(self,tag):
        if tag=='mark' and self.mark:
            pairs,cid,a=self.mark
            b=len(self.texts.get(cid,''))
            self.mark_rows[cid].append((a,b,pairs))
            self.mark=None
        if tag=='div' and self.current is not None:self.current=None
    def handle_data(self,data):
        if self.current is not None:self.texts[self.current]+=data

CSS='''*{box-sizing:border-box}html{scroll-behavior:smooth}body{margin:0;background:#eef2f5;color:#172b3b;font:15px/1.65 system-ui,"Microsoft YaHei","Noto Sans CJK SC",sans-serif}main{max-width:1120px;margin:0 auto;background:white;padding:42px 48px 80px}h1{font-size:32px;line-height:1.25;margin:0 0 14px}h2{font-size:23px;border-bottom:2px solid #d7e0e7;padding-bottom:8px;margin-top:44px}h3{font-size:18px;margin:26px 0 10px}p{margin:8px 0 14px}a{color:#145d8f;overflow-wrap:anywhere}small,.muted{color:#526777}.notice{border-left:4px solid #9e7328;background:#faf6e9;padding:12px 16px;margin:16px 0}table{width:100%;border-collapse:collapse;font-size:14px}th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #dce4e8;vertical-align:top;overflow-wrap:anywhere}th{background:#f0f5f8;color:#34546a}section.block{border-top:1px solid #dbe4e8;padding:12px 0 20px}section:target{outline:2px solid #507d9d;outline-offset:3px}.source-text{font:inherit;white-space:pre-wrap;overflow-wrap:anywhere;margin:10px 0}mark{color:inherit;background:transparent}.quote-hit{background:#fff0a0}.value-hit{background:#ffc77d;font-weight:bold}.relation-hit{text-decoration:underline 2px #2278bc;text-underline-offset:3px}img{max-width:100%;height:auto;border:1px solid #dce4e8}.links{display:flex;gap:8px;flex-wrap:wrap}.links a{font-size:12px}.legend span{padding:2px 6px;margin-right:12px}@media(max-width:650px){main{padding:20px}h1{font-size:25px}table{font-size:12px}}@media print{body{background:white}main{max-width:none;padding:0}mark{-webkit-print-color-adjust:exact;print-color-adjust:exact}a{color:inherit}section.block{break-inside:avoid}.filters{display:none}#knowledge-table tr[hidden]{display:table-row!important}}'''

CSS += """.filters{display:flex;gap:12px;align-items:end;flex-wrap:wrap;margin:12px 0}.filters label{display:grid;gap:4px;font-size:13px;color:#526777}.filters input,.filters select{padding:7px 9px;border:1px solid #c6d2db;border-radius:5px;background:white;color:#172b3b;font:inherit}.table-wrap{overflow-x:auto}#knowledge-table{min-width:640px}#knowledge-table th:nth-child(2){width:46%}#knowledge-table td:nth-child(3){white-space:nowrap}#knowledge-table td:not(:nth-child(2)){font-size:13px}#knowledge-table td:last-child{white-space:nowrap}#knowledge-table tr:target{background:#e6f0fa}.source-anchor{scroll-margin-top:24px}mark.focus-hit{outline:2px solid #2878b3;outline-offset:1px}"""
FILTER_JS = """<script>(()=>{const q=document.getElementById('search'),k=document.getElementById('kind'),o=document.getElementById('institution'),rows=[...document.querySelectorAll('#knowledge-table tbody tr')],c=document.getElementById('row-count');function filter(){let count=0;for(const r of rows){r.hidden=!(r.dataset.search.toLowerCase().includes(q.value.trim().toLowerCase())&&(!k.value||r.dataset.kind===k.value)&&(!o.value||r.dataset.institution===o.value));if(!r.hidden)count++}c.textContent=count+' 条'}q.addEventListener('input',filter);k.addEventListener('change',filter);o.addEventListener('change',filter);function reveal(){const hash=location.hash.slice(1),r=document.getElementById(hash);document.querySelectorAll('mark.focus-hit').forEach(m=>m.classList.remove('focus-hit'));if(r){for(let d=r.closest('details');d;d=d.parentElement.closest('details'))d.open=true}if(hash.startsWith('src-')&&r){const id=hash.slice(4),block=r.closest('[data-chunk]');if(block)block.querySelectorAll('mark').forEach(m=>{if(m.dataset.ids.split(' ').includes(id))m.classList.add('focus-hit')});r.scrollIntoView()}if(r&&r.closest('#knowledge-table')&&r.hidden){q.value=k.value=o.value='';filter();r.scrollIntoView()}}window.addEventListener('hashchange',reveal);window.addEventListener('beforeprint',()=>document.querySelectorAll('details').forEach(d=>d.open=true));reveal()})();</script>"""

SEARCH_FIELDS=('summary','quote','indicator','geography','reference_period','value','unit','original_institution','attribution','report_title','publication_date','information_subtype')


UNIT_MARK = '<br><strong class="unit-doubt">⚠ 单位待核</strong>'
CSS += ".unit-doubt{color:#8a5a00;background:#fff0a0;padding:1px 4px}"


def search_text(e):
    """Compact per-row search index: the reader-facing fields, not the whole record."""
    return ' '.join(str(x) for x in [*(e.get(k) for k in SEARCH_FIELDS),*e.get('subjects',[])] if x is not None)


def figure(e):
    """Value, unit and period of a numeric record, or empty for qualitative records."""
    if e.get('value') is None: return ''
    period='' if e.get('reference_period') in (None,'unknown') else e['reference_period']
    return ' '.join(x for x in (figure_value(e),period) if x)

CSS += """[hidden]{display:none!important}.structural-heading{margin:24px 0 0;padding:0;color:#233f52;font-size:17px;font-weight:650}.structural-heading .source-text{margin:0 0 4px}.compact-block{padding:10px 0 12px!important}.block-meta{font-size:12px;color:#617585}.appendix-return{margin:4px 0 0;text-align:right;line-height:1.4}.appendix-return a{font-size:12px;font-weight:400}.empty-source{color:#617585;font-size:13px}details.source-doc>summary{cursor:pointer;font-size:18px;font-weight:650;margin:26px 0 10px}details.source-doc>summary h3{display:inline;font-size:inherit;margin:0}.compact-block>summary{cursor:pointer}.table-wrap tbody tr{content-visibility:auto;contain-intrinsic-size:auto 45px}"""

def parallel_occurrences(rows, chunks):
    """Link a tabular and prose occurrence only when their checked fields agree."""
    groups = defaultdict(list)
    for row in rows:
        fields = ('source', 'original_institution', 'geography', 'indicator', 'reference_period',
                  'value', 'unit', 'basis', 'value_direction', 'information_type', 'information_subtype')
        values = {field: row.get(field) for field in fields}
        if any(values[field] in (None, '', 'unknown') for field in fields[:7]):
            continue
        # A chart label such as 2027e and prose 2027年 name the same year; an
        # approximate qualifier and an unsigned level do not distinguish the fact.
        values['reference_period'] = period_key(values['reference_period'])
        if values['value_direction'] == 'level':
            values['value_direction'] = None
        qualifier = row.get('qualifier')
        if qualifier not in (None, '约', '大约'):
            values['qualifier'] = qualifier
        groups[(tuple(values.items()), row.get('report_title'), row.get('publication_date'),
                row.get('attribution'))].append(row)
    matches = {}
    visual_kinds = {'visual_transcription', 'table_row'}
    for group in groups.values():
        by_kind = defaultdict(list)
        for row in group:
            if row['chunk_id'] in chunks:
                by_kind[chunks[row['chunk_id']]['kind'] in visual_kinds].append(row['id'])
        if len(by_kind[True]) == len(by_kind[False]) == 1:
            table, = by_kind[True]
            prose, = by_kind[False]
            matches.update({table: prose, prose: table})
    return matches


def render(docs, rows, raw_assets, retrieval_audit, output_dir=None, *, source_hashes):
    issues=[]
    status=retrieval_audit['status']
    chunks={}
    evidence={e['id']:e for e in rows}
    assets={}
    asset_hashes={}
    visuals={}
    spanmap=defaultdict(list)
    targets=defaultdict(lambda:defaultdict(list))
    valid=set()
    valid_anchor=0
    numeric_count=0
    if len(evidence)!=len(rows): issues.append('duplicate evidence ID')
    for src,doc in docs.items():
        for c in doc['chunks']:
            cid=c['chunk_id']
            ch=dict(c,source=src,source_hash=doc['source_hash'])
            if cid in chunks: issues.append('duplicate chunk '+cid)
            chunks[cid]=ch
        path=raw_assets.get(src)
        if path is None:
            issues.append('源文件缺失：'+src)
            continue
        assets[src]=path
        asset_hashes[src]=source_hashes[src]
    if set(docs)!=set(raw_assets):issues.append('原文件清单不一致')
    for eid,e in evidence.items():
        try:
            ch=chunks[e['chunk_id']]
            t=ch['text']
            if any(e.get(k)!=ch.get(k) for k in ('source','source_hash','location')):raise ValueError('证据位置或版本不符')
            a,b=locate(t,e['quote'],e.get('quote_start'))
            pending=[(ch['chunk_id'],a,b,'quote-hit',eid)]
            if e.get('value_literal') is not None:
                s=e['value_start']
                v=e['value_literal']
                if not isinstance(s,int) or not a<=s<s+len(v)<=b or t[s:s+len(v)]!=v:raise ValueError('数值锚点不符')
                pending.append((ch['chunk_id'],s,s+len(v),'value-hit',eid))
            for anchor in e.get('relation_anchors',[]):
                ac=chunks[anchor['chunk_id']]
                if ac['source']!=ch['source']:raise ValueError('关联锚点跨源')
                x,y=locate(ac['text'],anchor['quote'],quote_start=anchor.get('quote_start'))
                pending.append((ac['chunk_id'],x,y,'relation-hit',eid))
            for cid,x,y,role,i in pending:spanmap[cid].append((x,y,role,i))
            targets[ch["chunk_id"]][e.get("value_start") if e.get("value_literal") is not None else a].append(eid)
            valid.add(eid)
            numeric_count+=sum(z[3]=='value-hit' for z in pending)
            valid_anchor+=sum(z[3]=='relation-hit' for z in pending)
        except Exception as exc:issues.append('无法唯一高亮 '+eid+': '+str(exc))
    # Only load images actually referenced in the displayed appendix. No XML reparse.
    for src,doc in docs.items():
        locations={visual_location(c['location']) for c in doc['chunks'] if c['kind']=='visual_transcription' and spanmap.get(c['chunk_id'])}
        if not locations or src not in assets:
            continue
        try:
            with zipfile.ZipFile(assets[src]) as z:
                for meta in doc['visuals']:
                    loc=meta['location']
                    if loc not in locations:
                        continue
                    data=z.read(meta['media'])
                    if digest(data)!=meta['media_hash']:
                        raise ValueError('visual hash mismatch')
                    visuals[(src,loc)]=meta
                    assets[src+'#'+loc]=data
                    asset_hashes[src+'#'+loc]=meta['media_hash']
        except Exception as exc:
            issues.append('原图读取失败：'+src+': '+str(exc))
    def asset_size(x):
        return len(x) if isinstance(x,bytes) else x.stat().st_size
    external=sum(asset_size(x) for x in assets.values())>16*1024*1024
    asset_links={}
    if external and output_dir is None:
        raise ValueError('large report requires output directory')
    def asset_url(k,mime):
        item=assets[k]
        if not external:
            data=item if isinstance(item,bytes) else item.read_bytes()
            return data_uri(data,mime)
        if k not in asset_links:
            name=digest(k.encode())[7:27]+Path(k).suffix.lower()
            if not re.fullmatch(r'[a-f0-9]{20}(?:\.[a-z0-9]{1,12})?',name):
                name=digest(k.encode())[7:27]+'.bin'
            rel='attachments/'+name
            path=Path(output_dir)/rel
            path.parent.mkdir(parents=True,exist_ok=True)
            if path.exists():
                if file_digest(path)[0]!=asset_hashes[k]:
                    raise ValueError('attachment collision')
            elif isinstance(item,bytes):
                atomic(path,item)
            else:
                shutil.copyfile(item,path)
            asset_links[k]=rel
        return asset_links[k]
    title = '原子信息提取与原文核验报告'
    H=['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>'+esc(title)+'</title><style>'+CSS+'</style><main>','<h1>'+esc(title)+'</h1>','<!--blocked-warning-->','<h2 id="knowledge">1. 全部信息点和标签</h2>']
    labels={eid:f'K{i:03}' for i,eid in enumerate(evidence,1)}
    parallel = parallel_occurrences(rows, chunks)
    counts=Counter(e['information_type'] for e in evidence.values())
    subtype_counts=Counter(e['information_subtype'] for e in evidence.values())
    institutions=Counter(esc(e.get('original_institution')) for e in evidence.values())
    doubted={eid for eid,e in evidence.items() if unit_doubt(e)}
    if doubted:
        H.append(f'<div class="notice"><strong>单位待核 {len(doubted)} 条</strong>：单位未在原文引句或锚点中出现，请对照核对。<ul>'
                 +''.join(f'<li><a href="#{esc(eid)}">{labels[eid]}</a> {esc(unit_notice(evidence[eid]))}</li>'
                          for eid in evidence if eid in doubted)+'</ul></div>')
    H.append('<div class="filters"><label>搜索 <input id="search" type="search" placeholder="信息点、指标、时期、机构"></label><label>信息类型 <select id="kind"><option value="">全部</option>'+''.join(f'<option value="{esc(k)}">{esc(k)}</option>' for k in [k for k in TAXONOMY if k in counts])+'</select></label><label>原始机构 <select id="institution"><option value="">全部</option>'+''.join(f'<option value="{k}">{k}（{n}）</option>' for k,n in sorted(institutions.items(),key=lambda x:(-x[1],x[0])))+'</select></label><span id="row-count" aria-live="polite">'+str(len(evidence))+' 条</span></div>')
    H.append('<div class="table-wrap"><table id="knowledge-table"><thead><tr><th>编号</th><th>信息点</th><th>数值与时期</th><th>信息类型</th><th>原始机构</th><th>原文定位</th></tr></thead><tbody>')
    for eid,e in evidence.items():
        link=f'<a href="#src-{esc(eid)}">查看原文 →</a>' if eid in valid else '待核验'
        other = parallel.get(eid)
        if other:
            link += f'<br><a href="#{esc(other)}">同一取值 · {labels[other]}</a>'
        H.append(f'<tr id="{esc(eid)}" data-kind="{esc(e["information_type"])}" data-institution="{esc(e.get("original_institution"))}" data-search="{esc(labels[eid]+" "+search_text(e))}"><td>{labels[eid]}</td><td>{esc(e.get("summary"))}</td><td>{html.escape(figure(e))}{UNIT_MARK if eid in doubted else ""}</td><td>{esc(e["information_type"])}<br><small>{esc(e["information_subtype"])}</small></td><td>{esc(institution_label(e))}</td><td>{link}</td></tr>')
    H.append('</tbody></table></div>')
    H.append('<h2 id="appendix">2. 原文核验</h2>')
    if external: H.append('<p class="muted">移动报告时请同时保留 attachments/ 目录。</p>')
    H.append('<p class="legend"><span class="quote-hit">引文</span><span class="value-hit">指标取值</span><span class="relation-hit">关联依据</span></p>')
    default_hits=set()
    default_context=set()
    structural=set()
    shown_assets=set()
    visual_links={}
    for src,f in docs.items():
        headings,hits,context=appendix_layout(f,spanmap)
        visible=hits|context
        default_hits.update(hits)
        default_context.update(context-hits)
        structural.update(headings)
        web=f.get('web')
        H.append(f'<details class="source-doc"><summary><h3>'+esc(web['title'] if web and web['title'] else Path(src).name)+f'</h3> <small class="muted">{len(hits)} 个命中原文段落，点击展开</small></summary>')
        if web and web['url'].startswith(('https://','http://')):
            scope=' · 网页正文摘录' if web['capture_kind']=='article_excerpt' else ''
            H.append(f'<p><a href="{esc(web["url"])}">打开网页原文</a>{scope}</p>')
        if src in assets:
            name=Path(src).name
            shown_assets.add(src)
            H.append(f'<p><a data-asset="{esc(src)}" download="{esc(name)}" href="{asset_url(src,"application/octet-stream")}">下载原文</a></p>')
        if not hits:H.append('<p class="empty-source">本文件无已纳入的信息点。</p>')
        for i,c in enumerate(f['chunks'],1):
            cid=c['chunk_id']
            ch=chunks.get(cid)
            if not ch or cid not in visible:continue
            ids=sorted({x[3] for x in spanmap[cid]},key=lambda x:labels[x])
            is_heading=cid in headings and not ids
            klass='structural-heading' if is_heading else 'block compact-block'
            tag = 'section' if is_heading else 'details'
            H.append(f'<{tag} class="{klass}" id="{esc(cid)}" data-appendix-block="1">')
            if not is_heading:
                H.append(f'<summary class="block-meta">原文段落 {i:03} · {len(ids)} 条关联记录'+(' · PDF 第'+str(ch['page'])+'页' if 'page' in ch else '')+'</summary>')
            if ch['kind']=='visual_transcription':
                loc=visual_location(ch['location'])
                meta=visuals.get((src,loc))
                key=src+'#'+loc
                if meta is not None:
                    if key in visual_links:
                        H.append(f'<p><a href="#{visual_links[key]}">查看同一原图</a></p>')
                    else:
                        shown_assets.add(key)
                        anchor='visual-'+digest(key.encode())[7:27]
                        visual_links[key]=anchor
                        mime=mimetypes.guess_type(meta['media'])[0]
                        if mime in ('image/png','image/jpeg','image/gif','image/webp'):H.append(f'<p id="{anchor}"><img data-asset="{esc(key)}" loading="lazy" alt="原始嵌入图表" src="{asset_url(key,mime)}"></p>')
                        else:H.append(f'<p id="{anchor}"><a data-asset="{esc(key)}" download="{esc(Path(meta["media"]).name)}" href="{asset_url(key,"application/octet-stream")}">下载原图（不支持预览）</a></p>')
                else:issues.append('缺少图表原图：'+cid)
                H.append('<p class="muted">以下为视觉转录文本，需与上方原图核对。</p>')
            H.append(f'<div class="source-text" data-chunk="{esc(cid)}">'+paint(ch['text'],spanmap[cid],targets[cid])+'</div>')
            if ids:H.append('<div class="links">'+''.join(f'<a href="#{esc(eid)}">{labels[eid]} ↗</a>' for eid in ids)+'</div>')
            H.append('<div class="appendix-return"><a href="#knowledge" data-return-index="1">↑ 返回 1. 全部信息点和标签</a></div>')
            H.append(f'</{tag}>')
        H.append('</details>')
    # Validate actual emitted HTML rather than only inputs.
    parser=Inspect()
    parser.feed(''.join(H)+'</main></html>')
    missing_links=set(parser.links)-parser.ids
    if missing_links or parser.duplicate_ids:issues.append('HTML链接或ID错误：'+str(sorted(missing_links)+parser.duplicate_ids))
    visible_ids=default_hits|default_context
    if parser.return_links!=len(visible_ids):issues.append('附录返回索引链接数量不一致')
    if parser.texts!={cid:chunks[cid]['text'] for cid in visible_ids}:issues.append('HTML附录与文本块不一致')
    if parser.marks!=valid:issues.append('HTML高亮证据集合不一致')
    if {x for x in parser.ids if x.startswith('src-')}!={'src-'+x for x in valid}:issues.append('HTML信息点直达锚点集合不一致')
    if any(eid not in parser.ids for eid in evidence):issues.append('HTML信息点导航行缺失')
    for cid,spans in spanmap.items():
        intervals_by_id=defaultdict(list)
        for x,y,pairs in parser.mark_rows[cid]:
            for role,eid in pairs: intervals_by_id[role,eid].append((x,y))
        for a,b,role,eid in spans:
            intervals=[(x,y) for x,y in intervals_by_id[role,eid] if a<=x<y<=b]
            if sum(y-x for x,y in intervals)!=b-a:issues.append('HTML高亮区间错误：'+eid)
    if set(parser.assets)!=shown_assets:issues.append('HTML附件集合不一致')
    for key in shown_assets:
        try:
            if external:
                if parser.assets[key]!=asset_links[key] or file_digest(Path(output_dir)/asset_links[key])[0]!=asset_hashes[key]: raise ValueError()
            elif digest(base64.b64decode(parser.assets[key].split(',',1)[1],validate=True))!=asset_hashes[key]:raise ValueError()
        except Exception:issues.append('HTML原件/原图附件校验失败：'+key)
    report_status='passed' if not issues else 'blocked'
    audit=dict(attachment_mode='relative_files' if external else 'embedded',report_status=report_status,retrieval_status=status,files=len(raw_assets),chunks=len(chunks),appendix_chunks=len(parser.texts),default_hit_chunks=len(default_hits),default_context_headings=len(default_context),structural_heading_chunks=len(structural),default_hidden_chunks=len(chunks)-len(default_hits|default_context),evidence_count=len(evidence),highlighted_evidence=len(valid),numeric_anchors=numeric_count,relation_anchors=valid_anchor,information_rows=len(evidence),direct_links=len(valid),information_types=dict(counts),information_subtypes=dict(subtype_counts),classification_schema=TAXONOMY_VERSION,appendix_return_links=parser.return_links,original_attachments=len([x for x in raw_assets if x in parser.assets]),embedded_images=sum(k not in raw_assets for k in shown_assets),issues=issues,limitations=['原文解析视图，不保留原页版式','图像高亮在转录文本上','报告不验证语义召回、精确率或来源真实性'])
    # Only a blocked run needs a reader-facing warning; detailed quality records stay in audit.json.
    warning='<p class="notice">本次检索尚未完成，以下仅为部分结果。</p>' if report_status=='blocked' or status=='blocked' else ''
    return ''.join(H).replace('<!--blocked-warning-->',warning)+FILTER_JS+'</main></html>',audit


def evidence_report(atoms, titles, status):
    """A portable report of accepted evidence, without embedding original files."""
    from research_core.common import reader_location, unit_doubt, unit_notice
    from research_core.validate import display_quote

    labels = {"passed": "通过", "provisional": "暂定通过"}
    if status not in labels:
        raise ValueError("only accepted extraction results may be exported")
    rows = ['<h1>信息提取报告</h1>',
            '<p>验收状态：' + labels[status] + '；来源未独立核查。</p>',
            f'<p>{len(atoms)} 条信息</p>']
    doubted = [atom for atom in atoms if unit_doubt(atom)]
    if doubted:
        rows.append(f'<p><strong>单位待核 {len(doubted)} 条</strong></p><ul>'
                    + ''.join('<li>' + esc(unit_notice(atom)) + '</li>' for atom in doubted) + '</ul>')
    for index, atom in enumerate(atoms, 1):
        rows.append(f'<h2>{index}. {esc(atom["summary"])}</h2>')
        rows.append('<p>来源：' + esc(titles.get(atom["source"], atom["source"])) +
                    ' · ' + esc(reader_location(atom["location"])) + '</p>')
        rows.append('<p>证据标识：' + esc(atom["id"]) + ' · ' +
                    esc(atom["information_type"]) + '</p>')
        if unit_doubt(atom):
            rows.append('<p><strong style="background:#fff0a0">⚠ 单位待核：' + esc(atom["unit"]) + '</strong></p>')
        rows.append('<blockquote>' + esc(display_quote(atom)) + '</blockquote>')
    return ('<html lang="zh-CN"><body><main>' + ''.join(rows) + '</main></body></html>').encode("utf-8")


def report_body(page):
    """The visible body of our own generated publications, excluding controls."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(page, "html.parser")
    body = soup.find("main") or soup.body
    if body is None:
        raise ValueError("report body missing")
    for node in body.find_all(["script", "style", "link", "form", "button", "input", "select"]):
        node.decompose()
    if body.find(["img", "svg", "object", "iframe", "embed", "video", "audio"]):
        raise ValueError("unsupported embedded report media")
    return body


def report_markdown(page):
    """Convert the known evidence/selection report structure without model calls."""
    from bs4 import NavigableString

    def literal(value):
        return re.sub(r'([\\*_#\[\]<>|])', r'\\\1', value)

    def inline(node):
        return literal(" ".join(node.get_text(" ", strip=True).split()))

    def blocks(node):
        if isinstance(node, NavigableString):
            return literal(str(node).strip()) if str(node).strip() else ""
        if node.name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            return "#" * int(node.name[1]) + " " + inline(node)
        if node.name == "table":
            rows = [[inline(cell) for cell in row.find_all(["th", "td"], recursive=False)]
                    for row in node.find_all("tr")]
            if not rows:
                return ""
            if len({len(row) for row in rows}) != 1:
                raise ValueError("nonrectangular report table")
            rows.insert(1, ["---"] * len(rows[0]))
            return "\n".join("| " + " | ".join(row) + " |" for row in rows)
        if node.name == "blockquote":
            return "> " + inline(node)
        if node.name in {"ol", "ul"}:
            rows = []
            for index, child in enumerate(node.find_all("li", recursive=False), 1):
                value = blocks(child)
                marker = f"{index}. " if node.name == "ol" else "- "
                rows.append(marker + value.replace("\n", "\n   "))
            return "\n".join(rows)
        if node.name in {"p", "strong", "summary", "span", "a"}:
            return inline(node)
        return "\n\n".join(part for child in node.children if (part := blocks(child)))

    return (blocks(report_body(page)) + "\n").encode("utf-8")


def report_pdf(page):
    """Render the same report body with the installed PyMuPDF, never fetch resources."""
    from io import BytesIO
    import pymupdf

    body = report_body(page)
    for node in [body, *body.find_all(True)]:
        node.attrs = {key: value for key, value in node.attrs.items()
                      if key in {"colspan", "rowspan"}}
        if node.name in {"main", "section", "nav", "details"}:
            node.name = "div"
        elif node.name == "summary":
            node.name = "p"
        elif node.name == "a":
            node.name = "span"
    css = """body{font-family:sans-serif;font-size:11pt;line-height:1.5;color:#20252b}
    h1{font-size:19pt} h2{font-size:15pt} h3{font-size:12pt}
    p{margin:0 0 7pt;white-space:pre-wrap} blockquote{margin:0 0 8pt 12pt}
    table{border-collapse:collapse;width:100%;font-size:9pt;margin:7pt 0}
    th,td{border:0.5pt solid #bbb;padding:4pt;vertical-align:top}
    th{background-color:#eee} li{margin:0 0 5pt}"""
    story = pymupdf.Story(html=str(body), user_css=css)
    page_rect = pymupdf.paper_rect("a4")
    content_rect = pymupdf.Rect(42, 42, page_rect.width - 42, page_rect.height - 42)
    buffer = BytesIO()
    writer = pymupdf.DocumentWriter(buffer)
    try:
        for _ in range(2000):
            device = writer.begin_page(page_rect)
            more, filled = story.place(content_rect)
            story.draw(device)
            writer.end_page()
            if not more:
                break
            if pymupdf.Rect(filled).is_empty:
                raise ValueError("report PDF could not make pagination progress")
        else:
            raise ValueError("report PDF exceeds 2000 pages")
    finally:
        writer.close()
    return buffer.getvalue()
