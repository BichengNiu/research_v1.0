"""Project state, locks, credentials, upload inventory and validation."""
from io import BytesIO
from contextlib import nullcontext
import os
from pathlib import Path
import re
import shutil
from zipfile import BadZipFile, ZipFile

from filelock import FileLock

from research_core import common
from research_app import chatgpt, claude, credentials, host

ROOT = Path(__file__).resolve().parents[1]

FORMATS = ("docx", "pdf", "html", "md", "markdown", "txt", "xlsx", "csv")
FORMAT_HINT = "支持格式：DOCX、PDF、HTML、Markdown（.md、.markdown）、TXT、XLSX、CSV。"
LEGACY_OFFICE_HINT = "旧版 .doc / .xls 文件请另存为 .docx / .xlsx 后再上传。"
MAX_PROJECT_SOURCES = 20
MAX_PROJECT_BYTES = 60 * 1024 * 1024
MAX_SOURCE_BYTES = 20 * 1024 * 1024


AI_PROVIDERS = {"deepseek": host, "chatgpt": chatgpt, "claude": claude}
# Services billed to a subscription through a locally logged-in CLI; local mode only, no API key.
SUBSCRIPTIONS = ("chatgpt", "claude")


def data_root():
    return Path(os.environ.get("RESEARCH_DATA_DIR", ROOT / ".research-data")).resolve()


def project_lock(folder, name="write", *, timeout=0):
    # Keep locks outside the project directory so it can be moved while locked on Windows.
    return FileLock(folder.parent / f".{folder.name}.{name}.lock", timeout=timeout)


def read(path):
    return common.read_json(path)


def read_project(folder):
    path = folder / "state.json"
    try:
        return read(path)
    except (FileNotFoundError, ValueError):
        if path.exists():
            raise
        return None


def save(path, value):
    common.write_json(path, value, overwrite=True)


def save_project_key(folder, key, secret):
    with project_lock(folder, "credential", timeout=5):
        if not folder.is_dir():
            raise ValueError("项目不存在或已删除。")
        common.atomic(folder / ".deepseek-key", credentials.protect(folder, key, secret))
        return key


def read_project_key(folder, secret):
    try:
        protected = common.read_bytes(folder / ".deepseek-key")
    except (OSError, ValueError):
        return None
    return credentials.unprotect(folder, protected, secret)


def project_input_errors(name, uploads):
    errors = []
    if not name.strip():
        errors.append("请填写项目名称")
    if not uploads:
        errors.append("请上传资料")
    return errors


def upload_inventory(uploads, prefix):
    if len(uploads) > MAX_PROJECT_SOURCES:
        raise ValueError("资料数量超过 20 份，请减少上传文件")
    if sum(len(raw) for _, raw in uploads) > MAX_PROJECT_BYTES:
        raise ValueError("资料总大小超过 60 MiB，请减少上传文件")
    inventory = []
    seen = set()
    for index, (filename, raw) in enumerate(uploads, 1):
        filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
        suffix = Path(filename).suffix.lower().lstrip(".")
        if suffix in {"doc", "xls"}:
            raise ValueError(f"「{filename}」：{LEGACY_OFFICE_HINT}")
        if suffix not in FORMATS:
            raise ValueError(f"不支持「{filename}」的文件格式。{FORMAT_HINT}")
        if not raw:
            raise ValueError(f"「{filename}」是空文件，请重新上传")
        if len(raw) > MAX_SOURCE_BYTES:
            raise ValueError(f"「{filename}」超过单份 {MAX_SOURCE_BYTES // (1024 * 1024)} MiB 的大小限制")
        if suffix in {"docx", "xlsx"}:
            try:
                with ZipFile(BytesIO(raw)) as archive:
                    if sum(item.file_size for item in archive.infolist()) > 64 * 1024 * 1024:
                        raise ValueError(f"{filename} 解压后超过 64 MiB")
            except (BadZipFile, OSError) as exc:
                raise ValueError(f"「{filename}」无法打开，请检查原件是否损坏后重新上传。") from exc
        digest = common.digest(raw)
        if digest in seen:
            raise ValueError(f"「{filename}」与已上传资料内容完全相同，请移除重复文件")
        seen.add(digest)
        inventory.append(dict(label=filename, source=f"{prefix}/{index:03}.{suffix}", hash=digest))
    return inventory


def resolve_ai_settings(provider, settings=None):
    if provider not in AI_PROVIDERS:
        raise ValueError("不支持的 AI 服务。")
    service = AI_PROVIDERS[provider]
    settings = {} if settings is None else settings
    model_name = settings.get("model_name", service.MODEL)
    reasoning_effort = settings.get("reasoning_effort", service.DEFAULT_REASONING_EFFORT)
    if model_name not in service.MODELS or reasoning_effort not in service.REASONING_EFFORTS:
        raise ValueError("当前 AI 服务不支持所选模型或推理强度。")
    return {"model_name": model_name, "reasoning_effort": reasoning_effort}


def stage_project(folder, name, uploads, online, *, provider, api_key, credential_secret,
                  ai_settings=None, stage=nullcontext, source_prefix="sources"):
    with stage("核验 AI 设置和上传资料"):
        settings = resolve_ai_settings(provider, ai_settings)
        inventory = upload_inventory(uploads, source_prefix)
    with stage("创建资料目录"):
        (folder / "sources").mkdir(parents=True)
    for record, (_, raw) in zip(inventory, uploads, strict=True):
        with stage(f"保存原件 {record['source']} ({len(raw)} 字节)"):
            common.atomic(folder / record["source"], raw)
    if provider == "deepseek" and api_key:
        with stage("加密保存项目凭据"):
            save_project_key(folder, api_key, credential_secret)
    return dict(name=name.strip(), sources=inventory, online=online, phase="bibliography_queued",
                revision=0, calls_total=0, books={}, adapters={}, history=[], feedback=[], provider=provider,
                ai_settings=settings)


def resume_settings(state, provider, settings):
    """Preserve the original checkpoint namespace and record the actual service change."""
    settings = resolve_ai_settings(provider, settings)
    before = dict(provider=state["provider"], ai_settings=state["ai_settings"])
    after = dict(provider=provider, ai_settings=settings)
    if before == after:
        return {}
    changes = state.get("service_changes", [])
    return dict(after, checkpoint_service=state.get("checkpoint_service") or before,
                service_changes=[*changes, dict(phase=state["retry"], previous=before, current=after)])


UUID = re.compile(r"[a-f0-9]{32}")


def check_synthesis_feedback(folder, feedback):
    """Check that paragraph feedback can use the source draft's section mapping."""
    if feedback and (source_run := feedback[-1].get("source_run")):
        common.run_paths(folder, source_run, "synthesize")
        require_synthesis_mapping(folder / "checkpoints" / source_run / "large")


def require_synthesis_mapping(section_root):
    if section_root is None or not (mapping := section_root / "mapping.json").is_file():
        raise ValueError("旧版未分节草稿不支持段落修订，请重新综合")
    return mapping


def clear_run_checkpoints(folder, run):
    path = folder / "checkpoints" / run
    if path.is_dir():
        shutil.rmtree(path)
