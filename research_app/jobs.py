"""Project job orchestration, state transitions, model transport and background worker."""
from collections import Counter
from contextlib import contextmanager, suppress
from time import monotonic, sleep
from functools import partial, wraps
from concurrent.futures import ThreadPoolExecutor
import os
import sys
from pathlib import Path
from threading import Lock
from uuid import uuid4

from filelock import Timeout

from research_core import common
from research_app import chatgpt, host

ROOT = Path(__file__).resolve().parents[1]
from research_app import calls, intake, projects
from research_app.stages import analysis as analysis_mod
from research_app.stages.extraction import batches as batches_mod, contracts as contracts_mod, protocol as protocol_mod
from research_app.stages.synthesis import collaboration, pipeline as pipeline_mod, wire as wire_mod

WORKER_VERSION = tuple(
    (path.relative_to(ROOT).as_posix(), common.file_digest(path))
    for pattern in ("research_app/**/*.py", "research_core/**/*.py")
    for path in sorted(ROOT.glob(pattern))
)


JOBS = {"bibliography_queued": intake.bibliography,
        "retrieve_queued": batches_mod.retrieve_job,
        "synthesis_queued": pipeline_mod.synthesis_job, "publish_queued": pipeline_mod.publish,
        "analysis_explore_queued": analysis_mod.analysis_dialogue_job, "analysis_focus_queued": analysis_mod.analysis_dialogue_job,
        "analysis_execute_queued": analysis_mod.analysis_execute_job, "analysis_search_queued": analysis_mod.analysis_search_job,
        "analysis_web_queued": analysis_mod.analysis_web_job}
AI_JOBS = JOBS.keys() - {"publish_queued","analysis_search_queued","analysis_web_queued"}
BATCH_JOBS = {"bibliography_queued", "retrieve_queued"}


# Calls of the running job that its saved state does not include yet.
CALL_LEDGER = "calls.log"


class JobProgress(calls.RunProgress):
    """In-memory activity of one running background job, shown by the status panel."""

    def __init__(self):
        self.started = monotonic()
        self.calls = 0
        self.step = ""
        self.reused = 0
        self.empty_repairs = 0
        self.skipped_repairs = Counter()
        self.counts = Counter()
        self.response_dir = None
        self.response_namespace = None
        self.resource_error = None
        self.ledger = None
        self._lock = Lock()

    def open_ledger(self, folder, revision):
        """Count the calls of an attempt killed before it saved this revision, and log the coming ones."""
        path = folder / CALL_LEDGER
        lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
        lost = [category for saved, _, category in (line.partition(" ") for line in lines) if saved == str(revision)]
        if not lost:
            path.unlink(missing_ok=True)
        self.calls += len(lost)
        self.counts.update(lost)
        self.ledger = path, revision

    def record(self, step="", category="other"):
        with self._lock:
            self.check_resources()
            self.calls += 1
            self.step = step
            self.counts[category] += 1
            if self.ledger:
                # Written before the request goes out, so a process killed during it still counts it.
                path, revision = self.ledger
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(f"{revision} {category}\n")

    def check_resources(self):
        error = self.resource_error
        if error is not None:
            raise type(error)(str(error))

    def record_reuse(self):
        with self._lock:
            self.reused += 1

    def record_empty_repair(self):
        with self._lock:
            self.empty_repairs += 1

    def record_skipped_repair(self, reason):
        with self._lock:
            self.skipped_repairs[reason] += 1

    def counted(self, transport, *, phase):
        @wraps(transport)
        def call(instructions, payload, **kwargs):
            step = model_step(phase, instructions, payload)
            category = model_category(phase, instructions)
            # A phase-wide RESEARCH_<PROVIDER>_<PHASE>_TIMEOUT arrives in kwargs and stays authoritative.
            limit = category_timeout(category) if phase == "synthesis_queued" and "timeout" not in kwargs else None
            stop = calls.REPLAY_ONLY.get()
            path = refused = None
            if self.response_dir is not None:
                path = self.response_dir / (common.key([self.response_namespace, instructions, payload, kwargs]) + ".json")
                refused = path.with_suffix(".refused")  # a refused reply is asked again
                if path.is_file() and (stop or not refused.is_file()):
                    self.record_reuse()
                    if not stop:
                        calls.saved_reply(path)
                        return common.load_record(path)
                    # Replayed as it was seen and never withdrawn; a damaged reply is as good as a missing one.
                    with suppress(ValueError):
                        return common.load_record(path)
            if stop:
                raise stop()
            for attempt in range(2):
                self.record(step, category)
                try:
                    with host.guard_requests(self.check_resources):
                        response = transport(instructions, payload, **kwargs, **({"timeout": limit} if limit else {}))
                except (host.ModelBalanceError, host.ModelQuotaError) as exc:
                    with self._lock:
                        if self.resource_error is None:
                            self.resource_error = exc
                    raise
                except (host.ModelTimeoutError, host.ModelNetworkError) as exc:
                    if attempt or (phase == "retrieve_queued" and isinstance(exc, host.ModelTimeoutError)):
                        raise type(exc)(f"{step}：{exc}") from exc
                    sleep(2)
                else:
                    if path is not None:
                        common.save_record(path, response, overwrite=True)
                        refused.unlink(missing_ok=True)
                        calls.saved_reply(path)
                    return response
        call.run_progress = self
        return call


SYNTHESIS_CALL_CATEGORIES = (
    ("Plan one coherent", "outline"),
    ("A researcher returned one section", "outline"),
    ("Assign each supplied atom", "assignment"),
    ("Synthesize global abstract", "abstract"),
    ("Synthesize all evidence", "draft"),
    ("Repair only the supplied failing blocks", "repair"),
    ("Audit reviewed sections", "global_audit"),
    ("Each limitation was written", "limitations"),  # historical recordings
    ("Check the supplied editable limitations", "limitations"),
    ("COLLABORATION independent review", "review"),
    ("COLLABORATION cross examination", "debate"),
    ("COLLABORATION main adjudication", "verdict"),
    ("COLLABORATION targeted verification", "verify"),
)


def model_category(phase, instructions):
    if phase != "synthesis_queued":
        return phase or "other"
    return next((name for prefix, name in SYNTHESIS_CALL_CATEGORIES if instructions.startswith(prefix)), "other")


# Per-call timeout (seconds) by synthesis call category: about three times the slowest of the 116 timed calls in
# the round-4 baseline (repair 19 s, verify 10 s, outline 11 s, assignment 20 s, review/audit 55 s). Categories not
# listed (draft, other) keep the transport default. RESEARCH_CALL_TIMEOUT_<CATEGORY> overrides one category.
CALL_TIMEOUTS = {"repair": 90, "verify": 60, "outline": 60, "assignment": 90, "limitations": 150, "abstract": 150,
                 "verdict": 150, "review": 180, "global_audit": 180}


def category_timeout(category):
    limit = os.environ.get(f"RESEARCH_CALL_TIMEOUT_{category.upper()}")
    if limit is None:
        return CALL_TIMEOUTS.get(category)
    if not limit.isdecimal() or not 1 <= int(limit) <= 1800:
        raise ValueError("模型步骤超时配置必须在 1 到 1800 秒之间。")
    return int(limit)


def model_step(phase, instructions, payload):
    if phase == "synthesis_queued":
        source = payload.get("input", payload)
        if not isinstance(source, dict):
            source = payload
        section = source.get("section") or source.get("section_title")
        if instructions.startswith("COLLABORATION independent review"):
            step = "分节复核" if section else "综合复核"
        elif "verdict" in payload or "issues" in payload:
            step = "修订与验收"
        elif "sections" in payload:
            step = "通篇审查或汇总"
        else:
            step = "生成稿件"
        if section:
            return f"{step} · {section}"
        return f"综合 · {step}"
    if phase == "selection_queued":
        return "相关信息 · 整组判断" if "groups" in payload else "相关信息 · 分类"
    if phase == "retrieve_queued":
        return "提取 · 批次审查" if instructions == contracts_mod.REVIEW_PROMPT else "提取 · 批次提取"
    return {"bibliography_queued": "识别书目"}.get(phase, "研究分析")


def job_generator(state, api_key, *, compact=True, progress=None):
    provider, settings = state["provider"], state["ai_settings"]
    if provider in projects.SUBSCRIPTIONS and chatgpt.local_mode():
        service = projects.AI_PROVIDERS[provider]
        service.check_login()
        options = {}
        transport = service.generate
    elif provider == "deepseek" and api_key:
        options = {"api_key": api_key}
        transport = host.model
    else:
        raise ValueError("当前 AI 服务不可用，请检查本地订阅登录或填写 DeepSeek API Key。")
    progress = progress or JobProgress()
    progress.service = common.key([provider, settings])
    phase = state.get("phase")
    if phase:
        limit = os.environ.get(f"RESEARCH_{provider.upper()}_{phase.removesuffix('_queued').upper()}_TIMEOUT")
        if limit:
            if not limit.isdecimal() or not 1 <= int(limit) <= 1800:
                raise ValueError("模型步骤超时配置必须在 1 到 1800 秒之间。")
            options["timeout"] = int(limit)
    checkpoint = state.get("checkpoint_service") or state
    identity = [checkpoint["provider"], checkpoint["ai_settings"]]
    if compact and phase == "retrieve_queued":
        # ChatGPT is the protocol's default, so its saved response keys stay unchanged.
        service_option = {"service": provider} if provider == "claude" else {}
        generate = partial(progress.counted(protocol_mod.compact_atom_call, phase=phase),
                           **options, **service_option, **settings)
        identity += [contracts_mod.COMPACT_ATOM_FIELDS, contracts_mod.COMPACT_ATOM_OUTPUT_LIMIT, contracts_mod.COMPACT_ATOM_PROTOCOL]
    else:
        generate = partial(progress.counted(transport, phase=phase), **options, **settings)
        if phase == "synthesis_queued":
            generate = partial(wire_mod.compact_synthesis_call, generate=generate)
            identity.append("synthesis-wire-3")
    call = calls.bounded(generate, identity=identity)
    call.run_progress = progress
    return call


ERROR_FIELDS = ("error", "error_detail", "error_type")
UNEXPECTED_ERROR = "任务意外中断，已完成的进度已保存，可直接继续。如反复出现，请展开技术细节反馈给维护者。"


def error_chain(exc):
    """Name each explicit or implicit cause so a blocked job keeps its original reason."""
    causes = []
    while exc is not None and len(causes) < 5:
        causes.append(f"{type(exc).__name__}: {exc}")
        exc = exc.__cause__ if exc.__cause__ is not None or exc.__suppress_context__ else exc.__context__
    return "\n← ".join(causes)


def block_job(state, phase, exc, api_key):
    def hidden(text):
        return (text.replace(api_key, "[密钥已隐藏]") if api_key else text)[:4000]
    detail = hidden(error_chain(exc))
    sys.stderr.write(f"[任务受阻] {phase} | {detail}\n")
    sys.stderr.flush()
    # Researchers see an actionable message; the raw cause stays available for diagnosis.
    actionable = (ValueError, collaboration.CheckpointCorrupt)
    message = hidden(str(exc)) if isinstance(exc, actionable) else UNEXPECTED_ERROR
    state.update(phase="blocked", retry=phase, error=message, error_detail=detail, error_type=type(exc).__name__)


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
                         ai_settings=None, scoped_sources=False, progress=None):
    """Publish an intake workspace only after its bibliography job succeeds."""
    # Keep upload order in the ID because source paths are numbered in that order.
    project_id = (common.key(["intake-batch-1", [common.digest(raw) for _, raw in uploads]])[:32]
                  if scoped_sources else uuid4().hex)
    stage = partial(initialization_stage, project_id)
    with stage(f"初始化项目 ({len(uploads)} 份资料)"):
        with stage("检查必填项并准备工作区"):
            errors = projects.project_input_errors(name, uploads)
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
            state = projects.stage_project(folder, name, uploads, True, provider=provider, api_key=api_key,
                                  credential_secret=credential_secret, ai_settings=ai_settings, stage=stage,
                                  source_prefix=f"sources/{project_id}" if scoped_sources else "sources")
            with stage(f"准备 AI 连接 ({state['provider']})"):
                generate = job_generator(state, api_key)
            with stage("识别书目与图表"):
                intake.bibliography(folder, state, generate, stage=stage,
                                    **({"progress": progress} if progress else {}))
            with stage("保存核对状态"):
                state["revision"] += 1
                projects.save(folder / "state.json", state)
            with stage("发布项目"):
                common.shared(folder.rename, destination)
    return destination


def mutate(folder, revision, expected, **changes):
    with projects.project_lock(folder):
        path = folder / "state.json"
        state = projects.read_project(folder)
        if state is None or state["revision"] != revision or state["phase"] != expected:
            raise ValueError("运行已更新，请刷新后重试")
        if "adapters" in changes:
            for source, adapter in changes["adapters"].items():
                if state["adapters"].get(source) != adapter:
                    intake.validate_visual_confirmation(folder, state, source, adapter)
        if changes.get("phase") == "synthesis_queued":
            projects.check_synthesis_feedback(folder, changes.get("feedback", state.get("feedback")))
        reset_execution(state, changes.get("phase"), changes)
        updated = dict(state, **changes) | {"revision": revision + 1}
        if updated["phase"] == "retrieve_queued" and state["phase"] in {"bibliography_review", "blocked"}:
            books, images = intake.extraction_readiness(updated)
            if books or images:
                raise ValueError("请先确认全部资料信息及图片。")
        projects.save(path, updated)


def reset_execution(state, phase, updates):
    if phase not in AI_JOBS and phase != "selection_queued":
        return
    if state["phase"] == "blocked" and phase == state.get("retry") and not (
        {"retrieve_run", "synth_run", "selection_request"} & updates.keys()
    ):
        return
    for field in ("checkpoint_service", "service_changes", "model_calls", "model_call_counts", "empty_repair_responses",
                  "skipped_repairs", "reused_steps", "reused_delivery"):
        state.pop(field, None)


def add_calls(state, calls):
    """Count calls of the current run; `calls_total` spans every run and exists only for projects that tracked it from the start."""
    state["model_calls"] = state.get("model_calls", 0) + calls
    if "calls_total" in state:
        state["calls_total"] += calls


def calls_total_text(state):
    return f"累计 {state['calls_total']} 次 AI 调用" if "calls_total" in state else "累计 AI 调用次数：未记录"


def account_progress(state, progress):
    if progress:
        add_calls(state, progress.calls)
        state["model_call_counts"] = dict(Counter(state.get("model_call_counts", {})) + progress.counts)
        state["empty_repair_responses"] = state.get("empty_repair_responses", 0) + progress.empty_repairs
        state["skipped_repairs"] = dict(Counter(state.get("skipped_repairs", {})) + progress.skipped_repairs)
        state["reused_steps"] = state.get("reused_steps", 0) + progress.reused


def run_queued(folder, state, api_key, progress, work, *, generate=None, ai_job=True, compact=True):
    phase = state["phase"]
    if progress:
        progress.open_ledger(folder, state["revision"])
    try:
        if progress and phase == "synthesis_queued" and state.get("synth_run"):
            progress.response_dir = folder / "checkpoints" / state["synth_run"] / "responses"
            progress.response_namespace = common.key(
                [state["provider"], state["ai_settings"], state.get("checkpoint_service") or {}])
        if generate is None and ai_job:
            generate = job_generator(state, api_key, compact=compact, progress=progress)
        work(generate)
    except Exception as exc:
        block_job(state, phase, exc, api_key)
    account_progress(state, progress)


def work_once(folder, api_key, expected_revision=None, progress=None):
    progress = progress or JobProgress()
    try:
        with projects.project_lock(folder):
            path = folder / "state.json"
            state = projects.read_project(folder)
            if state is None:
                return
            phase = state["phase"]
            if phase not in BATCH_JOBS or (expected_revision is not None and
                                     state["revision"] != expected_revision):
                return
            provider = state["provider"]
            if phase in AI_JOBS and provider == "deepseek" and not api_key:
                return
            for field in ERROR_FIELDS:
                state.pop(field, None)
            run_queued(folder, state, api_key, progress, lambda generate: JOBS[phase](folder, state, generate),
                       ai_job=phase in AI_JOBS)
            state["revision"] += 1
            projects.save(path, state)
            (folder / CALL_LEDGER).unlink(missing_ok=True)
    except Timeout:
        return


class BackgroundWorker:
    """Run one job per project outside the Streamlit rerun while keeping credentials in memory."""

    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.lock = Lock()
        self.running = {}

    def submit(self, folder, work):
        """Start work(progress=...) unless this project already has a running job."""
        with self.lock:
            if folder in self.running:
                return
            progress = self.running[folder] = JobProgress()
        self.pool.submit(self.run, folder, work, progress)

    def progress(self, folder):
        with self.lock:
            return self.running.get(folder)

    def run(self, folder, work, progress):
        try:
            work(progress=progress)
        except Exception as exc:
            # The next status poll resubmits; keep the reason in the server log.
            sys.stderr.write(f"[后台任务] {folder.name} | {error_chain(exc)}\n")
            sys.stderr.flush()
        finally:
            with self.lock:
                del self.running[folder]
