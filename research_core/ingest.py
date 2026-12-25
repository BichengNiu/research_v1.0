"""Authorized files and web snapshots: one parser and one canonical document record."""
import csv, hashlib, io, re, zipfile, xml.etree.ElementTree as ET, posixpath
import ipaddress, socket, urllib.request, urllib.parse, urllib.error, uuid
from datetime import datetime, timezone
from pathlib import Path
from collections import Counter, defaultdict
from itertools import chain, islice, pairwise
from research_core.validate import validate_confirmation
from research_core.common import (safe_path, decode, VERSION, PARSE_VERSIONS, atomic, canonical, digest, key,
                    nonempty, parser_backend, read_json, write_json, file_digest, fields, sequence, seal, unseal, read_bytes, WEB_METADATA_FIELDS, WEB_TEXT_CAPTURE_KINDS, validate_web_metadata)

W='{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
M='{http://schemas.openxmlformats.org/officeDocument/2006/math}'

def short_heading(text):
    t=text.strip()
    return 0<len(t)<=48 and '\n' not in t and re.fullmatch(r'[^。！？；:：.!?;]+[:：]',t) is not None and not re.match(r'\d+[.、)]',t)

def word_parts(archive):
    """Only content parts and parts with relationships can supply text or images."""
    names = set(archive.namelist())
    return {name: ET.fromstring(archive.read(name)) for name in names
            if name.startswith("word/") and name.endswith(".xml") and (
                re.fullmatch(r"word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml", name)
                or posixpath.join(posixpath.dirname(name), "_rels", posixpath.basename(name)+".rels") in names)}


def word_text(node):
    return ''.join(e.text or '' if e.tag in (W+'t',M+'t') else '\t' if e.tag==W+'tab' else '\n' for e in node.iter() if e.tag in (W+'t',M+'t',W+'tab',W+'br'))


def parse_docx(raw, adapter=None):
    units=[]
    issues=[]
    # Reading-order position of each drawing: (part, blip ordinal) -> index in units.
    positions={}
    counts=defaultdict(int)
    def place_images(part, child):
        for _ in child.iter(A+'blip'):
            counts[part]+=1
            positions[part,counts[part]]=len(units)
    def walk(node, prefix, part):
        for i, child in enumerate(node,1):
            loc=f'{prefix}/{i}'
            if child.tag==W+'p':
                v=word_text(child)
                if v.strip():
                    style=child.find(W+'pPr/'+W+'pStyle')
                    outline=child.find(W+'pPr/'+W+'outlineLvl')
                    runs=[r for r in child.iter(W+'r') if word_text(r).strip()]
                    bold=bool(runs) and all((b:=r.find(W+'rPr/'+W+'b')) is not None and b.get(W+'val','1') not in ('0','false','off') for r in runs)
                    title=(style is not None and re.search(r'heading|title|标题',style.get(W+'val',''),re.I)) or outline is not None or (bold and len(v.strip())<=100 and not re.search(r'[。！？；.!?;]$',v.strip()))
                    units.append(dict(location=loc,kind='heading' if title or short_heading(v) else 'paragraph',text=v))
            elif child.tag==W+'tbl':
                for j,row in enumerate(child.findall(W+'tr'),1):
                    v=' | '.join('\n'.join(word_text(para) for para in cell.findall(W+'p')) for cell in row.findall(W+'tc'))
                    if v.strip(' |'): units.append(dict(location=f'{loc}/row {j}',kind='table_row',text=v))
            elif child.tag in (W+'sectPr',W+'pPr',W+'tblPr'): continue
            else:
                walk(child,loc,part)
                continue
            # A drawing is read after the text of its own paragraph or table.
            place_images(part, child)
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names=z.namelist()
        xml=word_parts(z)
        if 'word/document.xml' not in names: raise ValueError('missing document.xml')
        for n in sorted(names,key=lambda x:(x!='word/document.xml',x)):
            if not re.fullmatch(r'word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml',n): continue
            root=xml[n]
            suspicious={'drawing','pict','object','altChunk','ins','del','moveFrom','moveTo','fldSimple','instrText','txbxContent','sdt','vMerge','gridSpan'}
            found=sorted({e.tag.split('}')[-1] for e in root.iter() if e.tag.split('}')[-1] in suspicious})
            if any(e.tag.startswith(M) and e.tag not in (M+'oMath',M+'oMathPara',M+'r',M+'t',M+'rPr',M+'oMathParaPr') for e in root.iter()): issues.append(f'{n}: structured mathematical expression needs review')
            if found: issues.append(f'{n}: complex content needs review: {", ".join(found)}')
            if any(t.find('.//'+W+'tbl') is not None for t in root.iter(W+'tbl')): issues.append(f'{n}: nested tables')
            if n.endswith('document.xml'): walk(root.find(W+'body'),n+'/body',n)
            elif n.endswith(('footnotes.xml','endnotes.xml','comments.xml')):
                for note in root:
                    if note.get(W+'type') in ('separator','continuationSeparator'): continue
                    walk(note,n+'/id '+str(note.get(W+'id')),n)
            else: walk(root,n,n)
        if any(n.startswith(('word/embeddings/','word/media/','word/charts/','word/diagrams/')) for n in names): issues.append('embedded media/objects need inspection')
        return supplement(z,xml,units,issues,adapter,positions)

def parse_pdf(raw):
    import pymupdf
    from research_core.local_sources import csv_line

    units=[]
    issues=[]
    with pymupdf.open(stream=raw,filetype='pdf') as doc:
        if not doc.is_pdf: raise ValueError('file contents are not PDF')
        if doc.needs_pass: raise ValueError('encrypted PDF')
        if doc.embfile_count(): issues.append('embedded files need inspection')
        for i,page in enumerate(doc,1):
            drawings = page.get_drawings()
            tables = page.find_tables().tables if drawings else []
            page_units = []
            regions = []
            for table_number, table in enumerate(tables, 1):
                rows = table.extract()
                if not any(any(cell and cell.strip() for cell in row) for row in rows):
                    continue
                table_words = Counter(word for row in rows for cell in row if cell for word in cell.split())
                regions.append((pymupdf.Rect(table.bbox), table_words))
                for row_number, (row, geometry) in enumerate(zip(rows, table.rows, strict=True), 1):
                    if any(cell and cell.strip() for cell in row):
                        page_units.append(dict(location=f'page {i}/table {table_number}/row {row_number}',
                                               kind='csv_row', text=csv_line(row), page=i, bbox=list(geometry.bbox)))
            if page.get_images() or any(not any(area.contains(drawing['rect']) for area, _ in regions)
                                      for drawing in drawings) or page.first_annot or page.first_widget:
                issues.append(f'第 {i} 页有需要人工核对的图片、图形、批注或表单')
            for j,b in enumerate(page.get_text('blocks',sort=True),1):
                if b[6]!=0: continue
                # Text blocks may overlap a table and surrounding prose. Only suppress
                # blocks entirely covered by a recognized table.
                if any(area.contains(b[:4]) and not (Counter(b[4].split()) - words)
                       for area, words in regions):
                    continue
                v=b[4].strip('\n')
                if v.strip():
                    page_units.append(dict(location=f'page {i}/block {j}',kind='text_block',text=v,page=i,bbox=list(b[:4])))
            if not page_units:
                issues.append(f'第 {i} 页没有可读文本，请使用含文字层的 PDF')
            units.extend(sorted(page_units, key=lambda unit: (unit['bbox'][1], unit['bbox'][0])))
    return units,issues


TEXT_SUFFIXES = ('.txt', '.md', '.markdown')
TEXT_ENCODINGS = ('utf-8-sig', 'gbk')


def text_units(stream, *, markdown=False):
    fence = None
    for index, (line, next_line) in enumerate(pairwise(chain(stream, ('',))), 1):
        text = line.rstrip('\r\n')
        if not text.strip():
            continue
        level = None
        if markdown:
            marker = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', text)
            if fence:
                if marker and marker[1].startswith(fence) and not marker[2].strip():
                    fence = None
            elif marker:
                fence = marker[1]
            else:
                heading = re.match(r'^ {0,3}(#{1,6})(?:[ \t]+|$)', text)
                underline = re.fullmatch(r' {0,3}(=+|-+)[ \t]*[\r\n]*', next_line)
                if heading:
                    level = len(heading[1])
                elif underline and not re.match(r'^(?: {4}|\t| {0,3}(?:[>#]|[-+*][ \t]|\d+[.)][ \t]))', text):
                    level = 1 if underline[1].startswith('=') else 2
        location = f'line {index}'
        if level:
            location += f'/heading {level}'
        yield dict(location=location, kind='heading' if level or (
            not markdown and short_heading(text)) else 'line', text=text)


def delimited_rows(stream, suffix):
    delimiter = '\t' if suffix == '.tsv' else ','
    if suffix == '.csv':
        sample = stream.read(32768)
        stream.seek(0)
        def score(candidate):
            widths = defaultdict(int)
            for row in islice(csv.reader(io.StringIO(sample, newline=''), delimiter=candidate), 24):
                if len(row) > 1:
                    widths[len(row)] += 1
            return max(widths.values(), default=0), sum(widths.values())
        delimiter = max((',', ';', '\t'), key=score)
    physical_lines = []

    def tracked_lines():
        for line in stream:
            physical_lines.append(line)
            yield line

    reader = csv.reader(tracked_lines(), delimiter=delimiter, strict=True)
    previous = 0
    for row in reader:
        end = reader.line_num
        location = f'line {end}' if end == previous + 1 else f'lines {previous + 1}-{end}'
        yield location, row, ''.join(physical_lines).rstrip('\r\n'), delimiter
        physical_lines.clear()
        previous = end


def read_text(open_stream, consume):
    for encoding in TEXT_ENCODINGS:
        try:
            with open_stream(encoding) as stream:
                return consume(stream)
        except UnicodeDecodeError:
            continue
    raise TextReadError('无法识别文字编码，请将原件另存为 UTF-8 后再上传。')


class TextReadError(ValueError):
    pass


def parse(raw,suffix):
    if suffix in ('.html', '.xlsx'):
        from research_core.local_sources import html_units, xlsx_units
        return (html_units if suffix == '.html' else xlsx_units)(raw)
    if suffix in (*TEXT_SUFFIXES, '.csv', '.tsv'):
        def open_stream(encoding):
            return io.TextIOWrapper(io.BytesIO(raw), encoding=encoding, newline='')

        def consume(stream):
            if suffix in TEXT_SUFFIXES:
                return list(text_units(stream, markdown=suffix != '.txt'))
            from research_core.local_sources import csv_line
            return [dict(location=location, kind=suffix[1:] + '_row',
                         text=csv_line(row) if suffix == '.csv' and delimiter != ',' else original)
                    for location, row, original, delimiter in delimited_rows(stream, suffix)
                    if original.strip()]

        return read_text(open_stream, consume), []
    if suffix=='.pdf': return parse_pdf(raw)
    raise ValueError('unsupported format; no parser available')


R='{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
A='{http://schemas.openxmlformats.org/drawingml/2006/main}'

def image_occurrences(z, xml, *, include_data=True):
    names=set(z.namelist())
    media = {}
    for part,root in sorted(xml.items()):
        rel=posixpath.join(posixpath.dirname(part),'_rels',posixpath.basename(part)+'.rels')
        if rel not in names:
            continue
        targets={r.get('Id'):posixpath.normpath(posixpath.join(posixpath.dirname(part),r.get('Target',''))) for r in ET.fromstring(z.read(rel)) if r.get('Type','').endswith('/image') and r.get('TargetMode')!='External'}
        for i,node in enumerate(root.iter(A+'blip'),1):
            target=targets.get(node.get(R+'embed'))
            if target not in names:
                continue
            if target not in media:
                if include_data:
                    data = z.read(target)
                    media[target] = (data, digest(data))
                else:
                    with z.open(target) as stream:
                        checksum = hashlib.sha256()
                        for block in iter(lambda: stream.read(1024 * 1024), b''):
                            checksum.update(block)
                    media[target] = (None, 'sha256:' + checksum.hexdigest())
            data, checksum = media[target]
            yield dict(location=f'{part}/image {i}/{target}',media=target,media_hash=checksum),data

def images(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        xml=word_parts(z)
        return list(image_occurrences(z,xml))

def validate_adapter(adapter,source_hash):
    fields(adapter,('source_hash','images'),('confirmation',),label='adapter')
    if adapter['source_hash']!=source_hash: raise ValueError('adapter hash mismatch')
    if 'confirmation' in adapter: validate_confirmation(adapter['confirmation'])
    locations=set()
    for e in sequence(adapter['images'],'adapter images'):
        fields(e,('location','media_hash','status','method','review_note'),('text',),'adapter image')
        if not all(nonempty(e[k]) for k in ('location','media_hash','review_note')) or e['location'] in locations: raise ValueError('invalid or duplicate visual entry')
        if e['method'] not in ('visual_transcription','ocr_reviewed') or e['status'] not in ('transcribed','no_research_text'): raise ValueError('invalid visual method/status')
        if e['status']=='transcribed' and not nonempty(e.get('text')): raise ValueError('missing visual transcription')
        if e['status']=='no_research_text' and 'text' in e: raise ValueError('unexpected visual transcription')
        locations.add(e['location'])

def supplement(z, xml, units, issues, adapter, positions):
    inv=[m for m,_ in image_occurrences(z,xml,include_data=False)]
    entries=adapter.get('images',[]) if adapter else []
    by={e['location']:e for e in entries}
    expected={m['location'] for m in inv}
    if set(by)-expected: raise ValueError('unknown visual occurrence')
    resolved=[]
    placed=[]
    for m in inv:
        e=by.get(m['location'])
        loc=m['location']
        if not e: continue
        if e.get('media_hash')!=m['media_hash']: raise ValueError('media hash mismatch')
        if e.get('status')=='no_research_text':
            resolved.append(loc)
            continue
        text=e['text']
        # Retain entire visual as a single contextual unit, not headerless cells,
        # at the reading position of its drawing so it keeps its section context.
        part,ordinal=re.fullmatch(r'(.+)/image (\d+)/.+',loc).groups()
        placed.append((positions.get((part,int(ordinal)),len(units)),
                       dict(location=loc,kind='visual_transcription',text=text)))
        resolved.append(loc)
    for position,unit in reversed(sorted(placed,key=lambda item:item[0])):
        units.insert(position,unit)
    # Only discharge pure drawing/media flags when all embedded assets and drawings are simple images.
    media={n for n in z.namelist() if n.startswith('word/media/') and not n.endswith('/')}
    other=any(n.startswith(('word/embeddings/','word/charts/','word/diagrams/')) for n in z.namelist())
    drawings=[d for root in xml.values() for d in root.iter(W+'drawing')]
    simple=all(len(list(d.iter(A+'blip')))==1 and not any(x.get(R+'link') for x in d.iter(A+'blip')) for d in drawings)
    if inv and len(resolved)==len(inv) and media=={m['media'] for m in inv} and len(drawings)==len(inv) and simple and not other:
        issues=[x for x in issues if not (x.endswith('complex content needs review: drawing') or x=='embedded media/objects need inspection')]
    # Pictures no drawing places (VML backgrounds, buttons) never reach image review; name them.
    unscanned=sorted(media-{m['media'] for m in inv})
    if unscanned: issues.append('unscanned pictures: '+', '.join(unscanned))
    for m in inv:
        if m['location'] not in resolved: issues.append('unresolved visual: '+m['location'])
    return units,issues,[dict(m,resolved=m['location'] in resolved,**({k:by[m['location']][k] for k in ('method','review_note','status')} if m['location'] in resolved else {})) for m in inv]


SCHEMA='research-web/v1'
MAX_BYTES=12*1024*1024

def url_key(url):
    p=urllib.parse.urlsplit(url)
    if p.scheme.lower() not in ('http','https') or not p.hostname or p.username or p.password or p.port not in (None,80,443):
        raise ValueError('only public HTTP(S) URLs without credentials or nonstandard ports')
    host=p.hostname.lower().encode('idna').decode()
    if host=='localhost' or host.endswith(('.localhost','.local','.internal')): raise ValueError('local URL blocked')
    try:
        ip=ipaddress.ip_address(host)
        if not ip.is_global: raise ValueError('non-public IP blocked')
        if ip.version==6: host='['+host+']'
    except ValueError as e:
        if str(e)=='non-public IP blocked': raise
    port=p.port
    netloc=host+(f':{port}' if port and port!=(443 if p.scheme.lower()=='https' else 80) else '')
    return urllib.parse.urlunsplit((p.scheme.lower(),netloc,p.path or '/',p.query,''))

def check_public(url):
    u=url_key(url)
    p=urllib.parse.urlsplit(u)
    ips={r[4][0] for r in socket.getaddrinfo(p.hostname,p.port or (443 if p.scheme=='https' else 80),type=socket.SOCK_STREAM)}
    if not ips or any(not ipaddress.ip_address(x).is_global for x in ips): raise ValueError('non-public destination blocked')
    return u

class PublicRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req,fp,code,msg,headers,check_public(newurl))

def fetch(url):
    u=check_public(url)
    # Run only in a network sandbox; DNS checks alone are not a complete SSRF boundary.
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),PublicRedirect())
    with opener.open(urllib.request.Request(u,headers={'User-Agent':f'JinxuanResearch/{VERSION} (user-requested article capture)','Accept':'text/html,application/xhtml+xml'}),timeout=15) as r:
        content_type=r.headers.get_content_type()
        if content_type not in ('text/html','application/xhtml+xml'): raise ValueError('unsupported HTTP media type: '+content_type)
        data=r.read(MAX_BYTES+1)
        if len(data)>MAX_BYTES: raise ValueError('response exceeds capture limit')
        return data,url_key(r.geturl()),dict(status=r.status,content_type=content_type,etag=r.headers.get('ETag'),last_modified=r.headers.get('Last-Modified'))

def clean_text(s): return re.sub(r'\s+',' ',s).strip()

def parse_html(raw,url,*,allow_excerpt=False):
    from bs4 import BeautifulSoup
    soup=BeautifulSoup(raw,'html.parser')
    def meta(*names):
        for n in names:
            t=soup.find('meta',attrs={'property':n}) or soup.find('meta',attrs={'name':n})
            if t and t.get('content'): return clean_text(t['content'])
        return None
    root=soup.select_one('article') or soup.select_one('[itemprop="articleBody"]') or soup.select_one('main') or soup.select_one('[role="main"]')
    title=meta('og:title','twitter:title') or (clean_text(soup.h1.get_text(' ',strip=True)) if soup.h1 else None) or (clean_text(soup.title.get_text(' ',strip=True)) if soup.title else None)
    pub=meta('article:published_time','datePublished')
    if not pub and root:
        dt=root.select_one('time[itemprop="datePublished"][datetime]')
        if dt: pub=dt['datetime']
    publisher=meta('og:site_name','publisher')
    language=soup.html.get('lang') if soup.html else None
    canonical_link=soup.find('link',rel='canonical')
    canonical_hint=None
    if canonical_link and canonical_link.get('href'):
        try: canonical_hint=url_key(urllib.parse.urljoin(url,canonical_link['href']))
        except ValueError: pass
    issues=[]
    units=[]
    assets=[]
    if root is None: issues.append('article/main container missing; host-rendered capture required')
    else:
        if len(soup.select('article'))>1: issues.append('multiple article containers; boundary needs review')
        if root.name!='article' and not root.get('itemprop') and not root.select_one('article'): issues.append('generic main container; article boundary needs review')
        for tag in root.select('script,style,nav,form,button,noscript,[hidden],[aria-hidden="true"]'):
            if tag.parent is None: continue
            if tag.has_attr('hidden') or tag.get('aria-hidden')=='true':
                if clean_text(tag.get_text(' ',strip=True)): issues.append('hidden article text requires review')
            tag.decompose()
        for a in root.select('img,svg,canvas,video,iframe,object,embed'):
            assets.append({'kind':a.name,'url':urllib.parse.urljoin(url,a.get('src','')) if a.get('src') else None,'alt':a.get('alt')})
        if assets: issues.append('embedded visual/media requires inspection')
        tags=root.select('h1,h2,h3,h4,h5,h6,p,li,blockquote,pre,table,figcaption,dt,dd,time')
        containers={id(t) for t in tags if t.name!='table' and t.find('table') is not None}
        if containers:
            issues.append('table nested within another text block; order needs review')
        selected={id(t) for t in tags if id(t) not in containers}
        for t in tags:
            if id(t) in containers or any(id(a) in selected for a in t.parents):
                continue
            if t.name=='table':
                if t.select('table') or t.select('[rowspan],[colspan]'): issues.append('complex table spans/nesting require review')
                cap=t.find('caption')
                if cap: units.append({'kind':'table_caption','text':clean_text(cap.get_text(' ',strip=True))})
                for tr in t.find_all('tr'):
                    cells=tr.find_all(['th','td'],recursive=False)
                    if cells: units.append({'kind':'table_row','text':' | '.join(clean_text(c.get_text(' ',strip=True)) for c in cells)})
            else:
                text=clean_text(t.get_text(' ',strip=True))
                if text: units.append({'kind': 'heading' if t.name.startswith('h') else 'paragraph','text':text})
        # Detect text outside recognized blocks rather than silently dropping it.
        from bs4 import NavigableString, Comment
        for t in root.find_all(string=True):
            if not isinstance(t,NavigableString) or isinstance(t,Comment) or not clean_text(str(t)): continue
            if not any(id(a) in selected for a in t.parents):
                issues.append('unmapped article text requires review')
                break
        if not units: issues.append('no extractable article blocks')
    if not title: issues.append('title missing')
    body=' '.join(u['text'] for u in units)
    if re.search(r'captcha|verify you are human|access denied|enable javascript|subscribe to (?:read|continue)|sign in to continue',body,re.I): issues.append('access/interstitial or incomplete content suspected')
    if len(body)<80: issues.append('very short article; completeness uncertain')
    capture_kind='html'
    excerpt_issues={'generic main container; article boundary needs review',
                    'unmapped article text requires review', 'embedded visual/media requires inspection',
                    'hidden article text requires review', 'complex table spans/nesting require review',
                    'table nested within another text block; order needs review'}
    if allow_excerpt and issues and set(issues)<=excerpt_issues:
        prose=[unit for unit in units if unit['kind'] in ('heading','paragraph')]
        if sum(len(unit['text']) for unit in prose if unit['kind']=='paragraph')>=80:
            # Preserve only prose actually read from a bounded portion of the original HTML.
            capture_kind,units,issues,assets='article_excerpt',prose,[],[]
    return dict(schema=SCHEMA,url=url_key(url),title=title,publisher=publisher,publication_date=pub,language=language,canonical_hint=canonical_hint,capture_kind=capture_kind,status='partial' if issues else 'parsed',issues=sorted(set(issues)),assets=assets,units=units)

def parse_status(units,issues):
    return 'failed' if not units else 'partial' if issues else 'parsed'

def parse_snapshot(raw):
    return snapshot_units(decode(raw))

def snapshot_units(d):
    required={'schema','status','issues','units',*WEB_METADATA_FIELDS}
    if not isinstance(d,dict) or set(d)!=required or d['schema']!=SCHEMA or url_key(d['url'])!=d['url']: raise ValueError('invalid web snapshot schema')
    metadata={k:d[k] for k in WEB_METADATA_FIELDS}
    validate_web_metadata(metadata)
    if d['status'] not in ('parsed','partial','failed'): raise ValueError('invalid capture status')
    if not isinstance(d['issues'],list) or not all(isinstance(x,str) and x.strip() for x in d['issues']): raise ValueError('invalid issues')
    if d['status']=='parsed' and (d['issues'] or not d['title'] or d['capture_kind'] not in WEB_TEXT_CAPTURE_KINDS): raise ValueError('inconsistent parsed snapshot')
    if d['status']!='parsed' and not d['issues']: raise ValueError('incomplete capture requires explanation')
    if not isinstance(d['units'],list): raise ValueError('invalid unit list')
    units=[]
    for i,x in enumerate(d['units'],1):
        if set(x)!= {'kind','text'} or x['kind'] not in ('heading','paragraph','table_caption','table_row','footnote','visual_text') or not isinstance(x['text'],str) or not x['text'].strip(): raise ValueError('invalid web text block')
        units.append(dict(location=f'web/{i:05d}/{x["kind"]}',kind=x['kind'],text=x['text']))
    if d['capture_kind']=='article_excerpt' and (d['assets'] or any(u['kind'] not in ('heading','paragraph') for u in units)
            or sum(len(u['text']) for u in units if u['kind']=='paragraph')<80):
        raise ValueError('invalid article excerpt')
    issues=list(d['issues'])
    if not units: issues.append('no extractable content')
    elif all(u['kind']=='heading' for u in units): issues.append('no extractable article body')
    if d['capture_kind'] in ('search_preview','failed'): issues.append('capture is not complete source content')
    if d['assets']:
        for asset in d['assets']:
            if not isinstance(asset,dict) or not nonempty(asset.get('kind')):
                raise ValueError('invalid web asset')
            status=asset.get('status')
            if status=='no_research_text' and nonempty(asset.get('review_note')):
                continue
            index=asset.get('unit_index')
            if status=='transcribed' and nonempty(asset.get('review_note')) and type(index) is int and 0<=index<len(units) and units[index]['kind']=='visual_text':
                continue
            issues.append('unresolved web asset: '+str(asset.get('url') or asset['kind']))
    return units,list(dict.fromkeys(issues)),metadata

def event(store, data):
    d=safe_path(Path(store)/'events')
    d.mkdir(parents=True,exist_ok=True)
    p=d/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')+'-'+uuid.uuid4().hex[:8]+'.json')
    write_json(p,data)
    return str(p)

def recover_web(sources,store):
    pending=safe_path(store/'pending.json')
    if not pending.exists(): return
    tx=unseal(read_json(pending))
    target=safe_path(sources/tx['path'])
    if sources not in target.parents: raise ValueError('unsafe pending web path')
    current=file_digest(target)[0] if target.exists() else None
    data=canonical(tx['snapshot'])+b'\n'
    if current not in (tx['previous_hash'],digest(data)): raise ValueError('pending web source changed outside importer')
    if current!=digest(data): atomic(target,data)
    atomic(store/'registry.json',canonical(tx['registry'])+b'\n')
    pending.unlink()

def publish_web(sources,store,path,previous_hash,snapshot,registry):
    write_json(store/'pending.json',seal(dict(path=path,previous_hash=previous_hash,snapshot=snapshot,registry=registry)))
    recover_web(sources,store)

def capture_receipts(store,rows):
    if safe_path(store/'pending.json').exists(): raise ValueError('unfinished web import; retry importer first')
    registry=safe_path(store/'registry.json')
    if not registry.exists(): return []
    by={row['source']:row['source_hash'] for row in rows}
    result={}
    for rec in read_json(registry).values():
        source='sources/'+rec['path']
        if source not in by: continue
        if by[source]!=rec['source_hash']: raise ValueError('registered web source changed outside importer')
        receipt={k:rec[k] for k in ('source_hash','status','url','last_access','raw_hash')}
        if source in result:
            if result[source]!=receipt: raise ValueError('inconsistent web aliases')
            continue
        if rec.get('raw_hash'):
            archive=safe_path(store/'raw'/(rec['raw_hash'][7:]+'.html'))
            if file_digest(archive)[0]!=rec['raw_hash']: raise ValueError('raw archive hash mismatch')
        result[source]=receipt
    return [dict(source=k,**v) for k,v in sorted(result.items())]

def import_web(requested,sources,store,*,refresh=False,html=None,host=None,final_url=None,fetcher=fetch,allow_excerpt=False,path_prefix='web'):
    requested=url_key(requested)
    sources,store=safe_path(sources),safe_path(store)
    if sources==store or sources in store.parents or store in sources.parents: raise ValueError('web store must be separate from sources')
    sources.mkdir(parents=True,exist_ok=True)
    store.mkdir(parents=True,exist_ok=True)
    # One writer per project. Stable identity follows requested URL; verified aliases may use --final-url.
    registry=safe_path(store/'registry.json')
    recover_web(sources,store)
    reg=read_json(registry) if registry.exists() else {}
    rec=reg.get(requested)
    if rec and rec.get('raw_hash'):
        rp=safe_path(store/'raw'/(rec['raw_hash'][7:]+'.html'))
        if file_digest(rp)[0]!=rec['raw_hash']: raise ValueError('raw archive hash mismatch')
    existing=rec and safe_path(sources/rec['path'])
    if existing and sources not in existing.parents: raise ValueError('unsafe registered source path')
    if existing and existing.exists() and file_digest(existing)[0]!=rec['source_hash']: raise ValueError('registered web source changed outside importer')
    if rec and not refresh and html is None and host is None and existing.exists() and rec['status']=='parsed':
        return dict(action='reuse_snapshot',**rec,requested_url=requested,network_called=False,freshness='snapshot_not_refreshed')
    raw=None
    http={}
    observed_url=requested
    now=datetime.now(timezone.utc).isoformat()
    try:
        observed_url=url_key(final_url or requested)
        if host is not None:
            d=read_json(host)
            if d['url']!=observed_url or d['capture_kind'] not in ('host_rendered','search_preview'): raise ValueError('host capture URL/type mismatch')
            method=d['capture_kind']
        else:
            if html is not None:
                raw=read_bytes(html)
                method='saved_html'
            else:
                raw,observed_url,http=fetcher(requested)
                method='http'
            if len(raw)>MAX_BYTES: raise ValueError('capture exceeds limit')
            d=parse_html(raw,observed_url,allow_excerpt=allow_excerpt)
            if d['capture_kind']=='article_excerpt': method='article_excerpt'
        units,issues,_=snapshot_units(d)
        d['issues']=issues
        d['status']=parse_status(units,issues)
    except Exception as exc:
        observed_url=requested
        method='capture_failed'
        d=dict(schema=SCHEMA,url=observed_url,title=None,publisher=None,publication_date=None,language=None,canonical_hint=None,capture_kind='failed',status='failed',issues=[f'{type(exc).__name__}: {exc}'],assets=[],units=[])
    archive=safe_path(store/'raw')
    rawhash=None
    if raw is not None:
        rawhash=digest(raw)
        rp=safe_path(archive/(rawhash[7:]+'.html'))
        if not rp.exists(): atomic(rp,raw)
        elif file_digest(rp)[0]!=rawhash: raise ValueError('raw archive hash mismatch')
    # Follow a previously observed URL alias only if already registered; do not guess canonical equivalence.
    other=reg.get(observed_url)
    if rec and other and rec['path']!=other['path']:
        raise ValueError('URL alias conflicts with a separately registered source; review before merging')
    prior=rec or other
    path=prior['path'] if prior else path_prefix+'/'+digest(observed_url.encode())[7:31]+'.web.json'
    target=safe_path(sources/path)
    if sources not in target.parents: raise ValueError('unsafe registered source path')
    target_hash=file_digest(target)[0] if target.exists() else None
    if prior and target_hash is not None and target_hash!=prior['source_hash']: raise ValueError('registered web source changed outside importer')
    data=canonical(d)+b'\n'
    h=digest(data)
    receipt=dict(requested_url=requested,final_url=observed_url,accessed_at=now,method=method,http=http,raw_hash=rawhash,attempt_status=d['status'],issues=d['issues'],path=path,attempt_hash=h)
    # Preserve the exact previous snapshot before any replacement, including a failed
    # refresh. Only the current capture is eligible for a new retrieval plan.
    if target_hash is not None and target_hash != h:
        previous = safe_path(store/'snapshots'/(target_hash[7:]+'.json'))
        if previous.exists():
            if file_digest(previous)[0] != target_hash:
                raise ValueError('historical web snapshot hash mismatch')
        else:
            previous_data = read_bytes(target)
            if digest(previous_data) != target_hash:
                raise ValueError('web source changed during refresh')
            atomic(previous, previous_data)
        receipt['previous_hash'] = target_hash
    if target.exists() and not prior: raise ValueError('source path occupied outside registry')
    action='unchanged' if target_hash==h else 'updated' if prior else 'imported'
    entry=dict(path=path,source_hash=h,status=d['status'],url=observed_url,title=d['title'],last_access=now,raw_hash=rawhash)
    # Preserve aliases associated with same path. Raw capture and timestamp do not change semantic snapshot.
    for k,v in list(reg.items()):
        if v['path']==path: reg[k]=entry
    reg[requested]=entry
    reg[observed_url]=entry
    publish_web(sources,store,path,target_hash,d,reg)
    receipt.update(action=action,status=d['status'],source_hash=h,blocks=len(d['units']),title=d['title'])
    event(store,receipt)
    return receipt


def text_segments(text):
    start=0
    while start<len(text):
        end=min(start+4000,len(text))
        if end<len(text):
            # Prefer the last sentence/paragraph boundary near the limit, preserving exact text.
            boundaries=[m.end() for m in re.finditer(r'[。！？；!?;\n]',text[start+3000:end])]
            if boundaries:
                end=start+3000+boundaries[-1]
        yield start,text[start:end]
        start=end

WORD_PARTS={'document':'正文','header':'页眉','footer':'页脚','footnotes':'脚注','endnotes':'尾注','comments':'批注'}
_REVISION='修订痕迹（请对照原件核对）'
_FIELD='域代码（只保留显示结果）'
_MERGED='合并单元格（行列对应可能错位）'
CONTENT_CATEGORIES={
    'drawing':'绘图对象（图片另行逐张核对；形状、图示中的非文字内容未解析）',
    'pict':'旧式（VML）图形（其中图片不进入图片核对）','object':'嵌入对象（未解析）','altChunk':'外部嵌入内容（未解析）',
    'ins':_REVISION,'del':_REVISION,'moveFrom':_REVISION,'moveTo':_REVISION,'fldSimple':_FIELD,'instrText':_FIELD,
    'txbxContent':'文本框（文字并入所在段落，版式顺序未还原）','sdt':'内容控件（部分内容可能未解析）',
    'vMerge':_MERGED,'gridSpan':_MERGED}

def describe_issue(issue):
    """A parse issue as the researcher reads it; the other parsers already write Chinese."""
    if match:=re.fullmatch(r'word/([a-z]+)\d*\.xml: (.+)',issue):
        part,detail=WORD_PARTS[match[1]],match[2]
        if detail.startswith('complex content needs review: '):
            tags=set(detail.removeprefix('complex content needs review: ').split(', '))
            return part+'：'+'、'.join(dict.fromkeys(label for tag,label in CONTENT_CATEGORIES.items() if tag in tags))
        return part+'：'+{'structured mathematical expression needs review':'结构化公式（公式结构未解析）',
                         'nested tables':'嵌套表格（内层表格可能未解析）'}[detail]
    if issue=='embedded media/objects need inspection': return '文档含嵌入的图片、图表或对象文件，需对照原件核对'
    for prefix,label in (('unscanned pictures: ','未扫描的图片文件（不进入图片核对）：'),('unresolved visual: ','尚未核对的图片：')):
        if issue.startswith(prefix): return label+issue.removeprefix(prefix)
    return issue

def confirmable(issues):
    """A researcher may continue past a listed gap, never past a picture still awaiting review."""
    return bool(issues) and not any(x.startswith('unresolved visual: ') for x in issues)

def parse_document(raw, source, adapter=None):
    """Parse once. Visual supplements may add units, never replace native text."""
    h=digest(raw)
    suffix=Path(source).suffix.lower()
    backend=parser_backend(source)
    version=PARSE_VERSIONS[backend]
    rec=dict(source=source,source_hash=h,size=len(raw),backend=backend,parse_version=version,parse_status='failed',issues=[],chunks=[],adapter_hash=key(adapter),visuals=[])
    try:
        if adapter is not None: validate_adapter(adapter,h)
        if suffix=='.docx':
            units,issues,rec['visuals']=parse_docx(raw,adapter)
        elif adapter is not None and (adapter['images'] or 'confirmation' not in adapter):
            raise ValueError('visual adapter only supports DOCX')
        elif suffix=='.json':
            units,issues,rec['web']=parse_snapshot(raw)
        else:
            units,issues=parse(raw,suffix)
        seen=set()
        for u in units:
            loc,kind,text=u['location'],u['kind'],u['text']
            if not all(nonempty(x) for x in (loc,kind,text)) or loc in seen: raise ValueError('invalid or duplicate unit')
            seen.add(loc)
            if kind=='visual_transcription':
                from research_core.validate import visual_segments
                segments=visual_segments(text)
            elif kind in ('table_row','csv_row','tsv_row','visual_text'):
                segments=[(0,text)]
            else:
                segments=text_segments(text)
            for start,t in segments:
                position=loc if len(t)==len(text) else f'{loc}/chars {start+1}-{start+len(t)}'
                th=digest(t.encode())
                cid='CH'+key([source,h,position,th])[:24]
                rec['chunks'].append(dict(chunk_id=cid,location=position,kind=kind,text=t,text_hash=th,**{k:u[k] for k in ('page','bbox') if k in u}))
        rec['issues']=list(dict.fromkeys(issues if units else [*issues,'资料没有可读取的内容，请检查原件。']))
        confirmation=(adapter or {}).get('confirmation')
        # A confirmation covers exactly the list the researcher saw; any other list needs a new one.
        if (confirmation and rec['chunks'] and confirmable(rec['issues'])
                and sorted(confirmation['confirmed_issues'])==sorted(rec['issues'])):
            rec['confirmation']=confirmation
            rec['issues']=[]
        rec['parse_status']=parse_status(rec['chunks'],rec['issues'])
    except Exception as e:
        if isinstance(e, TextReadError):
            message = str(e)
        elif adapter is None and suffix in (*TEXT_SUFFIXES, '.pdf', '.docx', '.xlsx', '.html', '.csv'):
            message = '无法解析资料。请检查原件是否损坏、加密或与文件扩展名不符，再重新上传。'
        else:
            message = f'{type(e).__name__}: {e}'
        rec['issues']=[message]
        rec['chunks']=[]
        rec['visuals']=[]
    return rec
