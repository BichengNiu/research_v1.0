"""Project state, locks, credentials, upload inventory, initialization and state transitions."""
from functools import partial
from io import BytesIO
from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import re
import shutil
import sys
from time import monotonic
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from filelock import FileLock

from research_core import common
from research_app import chatgpt, credentials, host, intake

ROOT = Path(__file__).resolve().parents[1]

FORMATS = ("docx", "pdf", "html", "txt", "xlsx", "csv")
MAX_PROJECT_SOURCES = 20
MAX_PROJECT_BYTES = 60 * 1024 * 1024


AI_PROVIDERS = {"deepseek": host, "chatgpt": chatgpt}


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
        if suffix not in FORMATS:
            raise ValueError(f"不支持「{filename}」的文件格式")
        if not raw:
            raise ValueError(f"「{filename}」是空文件，请重新上传")
        if len(raw) > 20 * 1024 * 1024:
            raise ValueError(f"「{filename}」超过单份 20 MiB 的大小限制")
        if suffix in {"docx", "xlsx"}:
            try:
                with ZipFile(BytesIO(raw)) as archive:
                    if sum(item.file_size for item in archive.infolist()) > 64 * 1024 * 1024:
                        raise ValueError(f"{filename} 解压后超过 64 MiB")
            except (BadZipFile, OSError) as exc:
                raise ValueError(f"{filename} 无法打开") from exc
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
                revision=0, books={}, adapters={}, history=[], feedback=[], provider=provider,
                ai_settings=settings)


@contextmanager
def initialization_stage(project_id, label):
    prefix = f"[项目初始化 {project_id}] {label}"

    def emit(message):
        sys.stderr.write(f"{prefix} | {message}\n")
        sys.stderr.flush()

    start = monotonic()
    emit("开始")
    try:
        yield
    except BaseException as exc:
        emit(f"失败 {type(exc).__name__} ({monotonic() - start:.3f}s)")
        raise
    else:
        emit(f"完成 ({monotonic() - start:.3f}s)")


def initialize_workspace(workspace, name, uploads, *, provider, api_key, credential_secret,
                         ai_settings=None, scoped_sources=False):
    """Publish an intake workspace only after its bibliography job succeeds."""
    from research_app import jobs  # jobs imports this module
    # Keep upload order in the ID because source paths are numbered in that order.
    project_id = (common.key(["intake-batch-1", [common.digest(raw) for _, raw in uploads]])[:32]
                  if scoped_sources else uuid4().hex)
    stage = partial(initialization_stage, project_id)
    with stage(f"初始化项目 ({len(uploads)} 份资料)"):
        with stage("检查必填项并准备工作区"):
            errors = project_input_errors(name, uploads)
            if errors:
                raise ValueError("\n".join(errors))
            if provider == "deepseek" and not api_key:
                raise ValueError("请填写项目的 DeepSeek API Key。")
            workspace = Path(workspace).resolve()
            workspace.mkdir(parents=True, exist_ok=True)
            destination = workspace / project_id
            if destination.exists():
                raise ValueError("相同资料的入库批次已存在，请先完成或清理该批次。")
        with common.temporary_directory(prefix=".initializing-", dir=workspace) as temporary:
            # The same owner and project basenames preserve the encryption context after rename.
            folder = Path(temporary) / workspace.name / destination.name
            state = stage_project(folder, name, uploads, True, provider=provider, api_key=api_key,
                                  credential_secret=credential_secret, ai_settings=ai_settings, stage=stage,
                                  source_prefix=f"sources/{project_id}" if scoped_sources else "sources")
            with stage(f"准备 AI 连接 ({state['provider']})"):
                generate = jobs.job_generator(state, api_key)
            with stage("识别书目与图表"):
                intake.bibliography(folder, state, generate, stage=stage)
            with stage("保存核对状态"):
                state["revision"] += 1
                save(folder / "state.json", state)
            with stage("发布项目"):
                common.shared(folder.rename, destination)
    return destination


def mutate(folder, revision, expected, **changes):
    with project_lock(folder):
        path = folder / "state.json"
        state = read_project(folder)
        if state is None or state["revision"] != revision or state["phase"] != expected:
            raise ValueError("运行已更新，请刷新后重试")
        if "adapters" in changes:
            for source, adapter in changes["adapters"].items():
                if state["adapters"].get(source) != adapter:
                    intake.validate_visual_confirmation(folder, state, source, adapter)
        if changes.get("phase") == "synthesis_queued":
            check_synthesis_feedback(folder, changes.get("feedback", state.get("feedback")))
        reset_execution(state, changes.get("phase"), changes)
        updated = dict(state, **changes) | {"revision": revision + 1}
        if updated["phase"] == "retrieve_queued" and state["phase"] in {"bibliography_review", "blocked"}:
            books, images = intake.extraction_readiness(updated)
            if books or images:
                raise ValueError("请先确认全部资料信息及图片。")
        save(path, updated)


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


def reset_execution(state, phase, updates):
    from research_app import jobs  # jobs imports this module
    if phase not in jobs.AI_JOBS and phase != "selection_queued":
        return
    if state["phase"] == "blocked" and phase == state.get("retry") and not (
        {"retrieve_run", "synth_run", "selection_request"} & updates.keys()
    ):
        return
    for field in ("checkpoint_service", "service_changes", "model_calls", "model_call_counts", "empty_repair_responses",
                  "skipped_repairs", "reused_steps"):
        state.pop(field, None)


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
