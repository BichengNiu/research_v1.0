"""Model-call scheduling: the global call slots, bounded calls, ordered fan-out and the checked-call primitives."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from functools import wraps
import os
from threading import BoundedSemaphore, Event, Lock

from research_app import host
from research_core import common


def model_call_slots():
    """Concurrent model calls; RESEARCH_MODEL_CALLS overrides the default of 4."""
    raw = os.environ.get("RESEARCH_MODEL_CALLS", "4")
    if not raw.isdecimal() or not 1 <= int(raw) <= 16:
        raise ValueError("RESEARCH_MODEL_CALLS 必须是 1 到 16 的整数")
    return int(raw)


MAX_MODEL_CALLS = model_call_slots()
SLOTS = BoundedSemaphore(MAX_MODEL_CALLS)


def bounded(generate, *, identity=None, before_call=None):
    """Use one global slot, checking job cancellation after acquiring it."""
    if getattr(generate, "_research_bounded", False) is True:
        if identity is None:
            identity = generate.execution_identity
        if before_call is None and identity == generate.execution_identity:
            return generate
        generate = generate.__wrapped__
    @wraps(generate)
    def call(*args, **kwargs):
        if before_call is not None:
            before_call()
        with SLOTS:
            if before_call is not None:
                before_call()
            return generate(*args, **kwargs)
    call.execution_identity = identity
    call._research_bounded = True
    return call


MAX_RETRIEVAL_WORKERS = MAX_MODEL_CALLS


def retrieval_worker_count():
    try:
        workers = int(os.environ.get("RESEARCH_RETRIEVAL_WORKERS", MAX_RETRIEVAL_WORKERS))
    except ValueError as exc:
        raise ValueError("RESEARCH_RETRIEVAL_WORKERS must be an integer") from exc
    return min(MAX_RETRIEVAL_WORKERS, max(1, workers))


def fan_out(items, worker, generate):
    """Preserve result order, stop queued work on failure, retain completed checkpoints."""
    items = list(items)
    stopped = Event()
    failures = []
    failure_lock = Lock()

    def fail(exc):
        with failure_lock:
            if not stopped.is_set():
                failures.append(exc)
                stopped.set()

    def check_stop():
        if stopped.is_set():
            raise RuntimeError("并行模型任务已停止")

    call = bounded(generate, before_call=check_stop)

    def guarded_model(*args, **kwargs):
        try:
            return call(*args, **kwargs)
        except host.ModelTransportError as exc:
            fail(exc)
            raise

    guarded_model.execution_identity = call.execution_identity
    guarded_model.run_progress = getattr(generate, "run_progress", None)

    def guarded(item):
        try:
            check_stop()
            return worker(item, guarded_model)
        except BaseException as exc:
            fail(exc)
            raise

    results = [None] * len(items)
    with ThreadPoolExecutor(max_workers=retrieval_worker_count()) as pool:
        tasks = {pool.submit(guarded, item): index for index, item in enumerate(items)}
        try:
            for future in as_completed(tasks):
                results[tasks[future]] = future.result()
        except BaseException:
            stopped.set()
            for future in tasks:
                future.cancel()
            if failures:
                raise failures[0]
            raise
    return results


class RunProgress:
    """Marker base of the per-run progress object attached to a model call as ``run_progress``."""


def note_empty_repair(generate):
    progress = getattr(generate, "run_progress", None)
    if isinstance(progress, RunProgress):
        progress.record_empty_repair()


def note_reused(generate):
    progress = getattr(generate, "run_progress", None)
    if isinstance(progress, RunProgress):
        progress.record_reuse()


def cached(path, compute, *, read=None, reused=None):
    """Return the result stored at checkpoint ``path``, otherwise compute, store and return it.

    ``compute`` returns ``(record, result)``: the record is stored, the result is returned. ``read`` turns a stored
    record into the result (and may validate it). ``reused`` is the model callable whose run progress counts a hit.
    """
    if path.is_file():
        record = common.load_record(path)
        result = record if read is None else read(record)
        if reused is not None:
            note_reused(reused)
        return result
    record, result = compute()
    common.save_record(path, record)
    return result


def checked_call(generate, prompt, payload, validate, *, attempts, error_prefix, feedback=str, reject=None, error="",
                 call_errors=(ValueError, KeyError, TypeError), check_errors=(ValueError, KeyError, TypeError)):
    """Call the model, validate its response and retry with the failure as ``validation_feedback``.

    Returns ``(response, validated)``. Transport errors and truncated output are never retried. ``call_errors`` are
    retried when raised by the call, ``check_errors`` when raised by ``validate``; ``feedback`` renders the failure
    for the next attempt and ``reject`` keeps the refused response (copied before validation can change it).
    After ``attempts`` failures a ValueError carrying ``error_prefix`` and the last feedback is raised.
    """
    for _ in range(attempts):
        response = None
        try:
            response = generate(prompt, dict(payload, validation_feedback=error))
            raw = deepcopy(response) if reject is not None else None
        except (host.ModelTransportError, host.OutputTruncated):
            raise
        except call_errors as exc:
            error = feedback(exc)
            continue
        try:
            return response, validate(response)
        except (host.ModelTransportError, host.OutputTruncated):
            raise
        except check_errors as exc:
            if reject is not None:
                reject(raw, exc)
            error = feedback(exc)
    raise ValueError(error_prefix + error)
