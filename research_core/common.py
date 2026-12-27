"""Small shared storage primitives. Local single-writer library; checksums detect accidental corruption."""
import hashlib, json, math, os, re, tempfile, time, unicodedata, uuid
from contextlib import contextmanager
from pathlib import Path
VERSION = '0.9.1'
PARSE_VERSIONS = {'text':'text-4','docx':'docx-6','web':'web-4','pdf-local':'pdf-local-3',
                  'html-local':'html-local-2','xlsx-local':'xlsx-local-3'}
PREVIOUS_PARSE_VERSIONS = {'text':'text-3','pdf-local':'pdf-local-2',
                           'html-local':'html-local-1','xlsx-local':'xlsx-local-2'}
RETRIEVE_VERSION = 'retrieve-8'
TAXONOMY_VERSION = 'taxonomy-1'
# Windows denies replacing, deleting or opening a file while another handle (a reader, antivirus) briefly holds it.
WINDOWS = os.name == 'nt'
SHARING_RETRY_SECONDS = 2.0


def supported_parse_version(backend, version):
    return isinstance(version, str) and (version == PARSE_VERSIONS.get(backend)
                                         or version == PREVIOUS_PARSE_VERSIONS.get(backend))

def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
def digest(data): return 'sha256:' + hashlib.sha256(data).hexdigest()
def file_digest(path):
    path=regular_file(path)
    h=hashlib.sha256()
    size=0
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):
            h.update(block)
            size+=len(block)
    return 'sha256:'+h.hexdigest(),size

def key(value): return digest(canonical(value))[7:]

def visual_location(location):
    return location.split("/chars ",1)[0]


# Reader-facing position of each parser location format (ingest.py, local_sources.py).
_READER_LOCATIONS = (
    (r'.*/image (\d+)/.*', ('图片{0}', 'image {0}')),
    (r'word/document\.xml/body/(\d+)(?:/\d+)*/row (\d+)', ('第{0}段表格第{1}行', 'para. {0}, table row {1}')),
    (r'word/document\.xml/body/(\d+)(?:/.*)?', ('第{0}段', 'para. {0}')),
    (r'word/footnotes\.xml/id (-?\d+)(?:/.*)?', ('脚注{0}', 'footnote {0}')),
    (r'word/endnotes\.xml/id (-?\d+)(?:/.*)?', ('尾注{0}', 'endnote {0}')),
    (r'word/comments\.xml/id (-?\d+)(?:/.*)?', ('批注{0}', 'comment {0}')),
    (r'word/header\d*\.xml(?:/.*)?', ('页眉', 'header')),
    (r'word/footer\d*\.xml(?:/.*)?', ('页脚', 'footer')),
    (r'page (\d+)(?:/.*)?', ('第{0}页', 'p. {0}')),
    (r'line (\d+)', ('第{0}行', 'line {0}')),
    (r'lines (\d+)-(\d+)', ('第{0}–{1}行', 'lines {0}–{1}')),
    (r'web/0*(\d+)/.*', ('网页第{0}段', 'web para. {0}')),
    (r'HTML block (\d+) \(.*\)', ('网页第{0}段', 'web para. {0}')),
    (r'(.+)!\$?[A-Z]+\$?(\d+)(?::.*)?', ('工作表「{0}」第{1}行', 'sheet "{0}" row {1}')),
)


def period_key(period):
    """A chart label such as 2027e and prose 2027年 name the same year."""
    return re.sub(r'^(\d{4})(?:年|[ef])$', r'\1', period)


def figure_value(e):
    """Qualifier, value and unit of a numeric record; an unsigned decline is marked 下降."""
    unit = '' if e.get('unit') in (None, 'unknown') else e['unit']
    value = str(e['value'])
    if e.get('value_direction') == 'down' and value[:1] not in ('-', '−'):
        value = '下降 ' + value
    return str(e.get('qualifier') or '') + value + unit


def _printed(text):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', text)).casefold()


def unit_doubt(atom):
    """True when the model's unit is printed neither in the atom's quote nor in a relation anchor."""
    unit = atom.get('unit')
    if atom.get('value') is None or unit in (None, '', 'unknown'):
        return False
    # A worded fraction (三分之一) carries the host's ratio unit.
    if unit == '比例' and not re.search(r'\d', str(atom.get('value_literal'))):
        return False
    quotes = _printed(' '.join([atom['quote'], *(a['quote'] for a in atom.get('relation_anchors', []))]))
    # A percent sign and the word "percent" are the same printed unit.
    forms = ('%', 'percent', 'per cent') if _printed(unit) == '%' else (unit,)
    if any(_printed(form) in quotes for form in forms):
        return False
    parts = unit.split()
    literal = atom.get('value_literal')
    if len(parts) > 1 and isinstance(literal, str) and literal:
        from research_core.numbers import NUM
        number = re.search(rf'{NUM}(?:\s*[-—–]\s*{NUM})?', literal)
        if number is None:
            return True
        texts = [atom['quote'], *(a['quote'] for a in atom.get('relation_anchors', []))]
        for split in range(1, len(parts)):
            pattern = re.escape(_printed(''.join(parts[:split]))) + re.escape(_printed(number.group())) + re.escape(_printed(''.join(parts[split:])))
            if any(re.search(pattern, _printed(text)) for text in texts):
                return False
    return True


def unit_notice(atom, zh=True):
    """The researcher's check line for one doubted unit, with its evidence ID and source quote."""
    if zh:
        return f"{atom['id']}：「{atom['summary']}」的单位「{atom['unit']}」未在引句或锚点原文中出现；原文：{atom['quote']}"
    return (f"{atom['id']}: the unit \"{atom['unit']}\" of \"{atom['summary']}\" is not printed in its quote "
            f"or anchors; source: {atom['quote']}")


def institution_label(e):
    institution, via = e.get('original_institution'), e.get('attribution')
    return f'{institution}（经 {via} 转引）' if institution and via else institution


def reader_location(location, zh=True):
    """Short position a reader can find in the original file; unknown formats are shown as recorded."""
    for pattern, labels in _READER_LOCATIONS:
        match = re.fullmatch(pattern, location)
        if match:
            return labels[0 if zh else 1].format(*match.groups())
    return location
def decode(data):
    def pairs(items):
        result={}
        for k,v in items:
            if k in result: raise ValueError('duplicate JSON key: '+k)
            result[k]=v
        return result
    def invalid(value): raise ValueError('invalid JSON constant: '+value)
    def finite(value):
        number=float(value)
        if not math.isfinite(number): invalid(value)
        return number
    return json.loads(data,object_pairs_hook=pairs,parse_constant=invalid,parse_float=finite)
def shared(operation, *args):
    """Run a file operation, waiting a bounded time for transient Windows sharing denials."""
    deadline=time.monotonic()+SHARING_RETRY_SECONDS
    delay=0.005
    while True:
        try: return operation(*args)
        except PermissionError:
            if not WINDOWS or time.monotonic()>=deadline: raise
        time.sleep(delay)
        delay=min(delay*2,0.05)
@contextmanager
def temporary_directory(**options):
    """TemporaryDirectory whose removal waits out transient Windows sharing denials."""
    folder=tempfile.TemporaryDirectory(**options)
    try: yield folder.name
    finally: shared(folder.cleanup)
def read_bytes(path):
    path=regular_file(path)
    return shared(path.read_bytes)
def read_json(path): return decode(read_bytes(path))
def safe_path(path):
    path=Path(path).absolute()
    if '..' in path.parts: raise ValueError('unsafe parent traversal: '+str(path))
    if any(p.is_symlink() for p in (path,*path.parents)): raise ValueError('unsafe symlink path: '+str(path))
    return path

def regular_file(path):
    path=safe_path(path)
    if not path.is_file(): raise ValueError('missing or non-regular file: '+str(path))
    return path

def project_root(project):
    p=safe_path(project)
    for name in ('sources','library','output'): safe_path(p/name)
    return p

def seal(value): return {**value,'checksum':digest(canonical(value))}
def unseal(value):
    if not isinstance(value,dict): raise ValueError('invalid publication object')
    payload={k:v for k,v in value.items() if k!='checksum'}
    if value.get('checksum')!=digest(canonical(payload)): raise ValueError('publication checksum mismatch')
    return payload

def publication_files(folder, *, captured=None):
    captured={} if captured is None else captured
    paths=sorted(folder.rglob('*'))
    files={}; directories=set(); used=set()
    for p in paths:
        safe_path(p)
        if p.is_dir(): directories.add(p); continue
        if not p.is_file(): raise ValueError('invalid publication file type')
        used.update(parent for parent in p.parents if parent!=folder and folder in parent.parents)
        name=p.relative_to(folder).as_posix()
        if name in captured:
            captured[name]=p.read_bytes()
            files[name]=digest(captured[name])
        elif name!='audit.json': files[name]=file_digest(p)[0]
    if directories!=used: raise ValueError('unexpected empty publication directory')
    return files

def write_json(path, value, overwrite=False):
    if Path(path).exists() and not overwrite: raise FileExistsError(path)
    atomic(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False).encode()+b'\n')
def write_jsonl(path, rows):
    if Path(path).exists(): raise FileExistsError(path)
    atomic(path,b''.join(canonical(x)+b'\n' for x in rows))
def atomic(path,data):
    path=safe_path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
            tmp=f.name
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        shared(os.replace,tmp,path)
    finally:
        if tmp and os.path.exists(tmp): shared(os.unlink,tmp)
def save_record(path,payload,*,overwrite=False):
    write_json(path,{'payload':payload,'checksum':digest(canonical(payload))},overwrite=overwrite)
def read_record(path):
    record=read_json(path)
    return record_payload(record),record['checksum']

def load_record(path):
    return read_record(path)[0]
def quarantine(path, library):
    path=Path(path)
    target=Path(library)/'quarantine'/(path.stem+'-'+uuid.uuid4().hex+path.suffix)
    target.parent.mkdir(parents=True,exist_ok=True)
    path.rename(target)
    return target

def inventory(root):
    root=Path(root)
    if not root.is_dir(): raise ValueError('sources must be a directory')
    result=[]
    def fail(error): raise error
    for base,dirs,files in os.walk(root,followlinks=False,onerror=fail):
        for d in list(dirs):
            p=Path(base)/d
            if p.is_symlink():
                result.append(p)
                dirs.remove(d)
        result.extend(Path(base)/n for n in files)
    return sorted(result,key=lambda p:p.relative_to(root).as_posix())
def source_name(root,p): return 'sources/'+p.relative_to(root).as_posix()
def source_path(root,source):
    root=safe_path(root)
    rel=Path(source).relative_to('sources')
    if '..' in rel.parts or rel.is_absolute(): raise ValueError('invalid source path')
    p=safe_path(root/rel)
    if p.is_symlink() or not p.is_file() or root not in p.resolve().parents: raise ValueError('blocked source '+source)
    return p
def nonempty(x): return isinstance(x,str) and bool(x.strip())


def parser_backend(source):
    suffix=Path(source).suffix.lower()
    if suffix=='.pdf': return 'pdf-local'
    if suffix=='.html': return 'html-local'
    if suffix=='.xlsx': return 'xlsx-local'
    return 'docx' if suffix=='.docx' else 'web' if suffix=='.json' else 'text'

def fields(obj, required, optional=(), label='object'):
    if not isinstance(obj,dict):
        raise ValueError('invalid '+label)
    missing=set(required)-set(obj)
    extra=set(obj)-set(required)-set(optional)
    if missing or extra:
        raise ValueError(f'{label}: missing fields {sorted(missing)}, unknown fields {sorted(extra)}')


def sequence(obj, label):
    if not isinstance(obj,list):
        raise ValueError('invalid '+label+' list')
    return obj


WEB_METADATA_FIELDS=('url','title','publisher','publication_date','language','canonical_hint','capture_kind','assets')
WEB_TEXT_CAPTURE_KINDS=('html','host_rendered','article_excerpt')

def validate_web_metadata(web):
    fields(web,WEB_METADATA_FIELDS,label='web provenance')
    if not nonempty(web['url']) or web['capture_kind'] not in (*WEB_TEXT_CAPTURE_KINDS,'search_preview','failed') or not isinstance(web['assets'],list): raise ValueError('invalid web provenance')
    if any(web[k] is not None and not nonempty(web[k]) for k in WEB_METADATA_FIELDS[1:6]): raise ValueError('invalid web metadata')

def distinct_contexts(provenance):
    a,b=(provenance.get(k) for k in ('first_context','second_context'))
    return nonempty(a) and nonempty(b) and a.strip()!=b.strip()

def run_paths(project,run,stage):
    if not isinstance(run,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',run): raise ValueError('invalid run ID')
    base=project_root(project)/'output'
    return safe_path(base/run),safe_path(base/('.'+stage+'-'+run))

def ensure_available(project,run):
    final,r=run_paths(project,run,'retrieve')
    _,s=run_paths(project,run,'synthesize')
    _,a=run_paths(project,run,'analyze')
    if any(p.exists() for p in (final,r,s,a)): raise ValueError('run already exists: '+run)

def record_payload(obj):
    fields(obj,('payload','checksum'),label='record')
    if obj['checksum']!=digest(canonical(obj['payload'])): raise ValueError('record checksum mismatch')
    return obj['payload']
