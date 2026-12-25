"""Shared plumbing of the subscription services, which drive a locally logged-in vendor CLI."""
from io import BytesIO
import json
import os
from queue import Empty, Queue
import re
import subprocess
from threading import Lock, Thread

from PIL import Image, ImageOps
from research_app.host import (
    InvalidModelOutput, ModelTransportError, _cassette_record, _cassette_replay,
)

_login_lock = Lock()
_logins = {}


def local_mode():
    return os.environ.get("RESEARCH_LOCAL_DEV") == "1"


def open_login(service, command, env, *, stdin=subprocess.DEVNULL):
    """Start the CLI's browser login unless one of this service is still waiting."""
    with _login_lock:
        process = _logins.get(service)
        if process is not None and process.poll() is None:
            return
        try:
            _logins[service] = subprocess.Popen(
                command, env=env, stdin=stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            raise ValueError("无法打开登录流程，请重试。") from None


def first_reply(command, env, cwd, messages, matches):
    """Send JSON lines to a CLI server and return the first reply `matches` accepts; raises on failure."""
    with subprocess.Popen(
        command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
    ) as process:
        replies = Queue()

        def read_reply():
            for line in process.stdout:
                try:
                    reply = json.loads(line)
                except ValueError:
                    continue
                if isinstance(reply, dict) and matches(reply):
                    replies.put(reply)
                    return
            replies.put({})

        reader = Thread(target=read_reply, daemon=True)
        reader.start()
        try:
            process.stdin.write("".join(json.dumps(message) + "\n" for message in messages))
            process.stdin.flush()
            return replies.get(timeout=10)
        finally:
            process.terminate()
            reader.join(timeout=1)


# Everything a CLI probe can raise; the quota checks report it as "unknown".
PROBE_ERRORS = (OSError, ValueError, TypeError, KeyError, Empty)


def all_below_limit(used_percentages):
    if used_percentages and all(type(value) in (int, float) for value in used_percentages):
        return all(value < 100 for value in used_percentages)
    return None


def generate(core, instructions, payload, *, model_name, reasoning_effort, timeout, output_schema, **attachments):
    """One CLI call; RESEARCH_MODEL_CASSETTE record/replay shares the host cassette (text-only calls)."""
    options = dict(model_name=model_name, reasoning_effort=reasoning_effort, timeout=timeout,
                   output_schema=output_schema)
    mode, _, path = os.environ.get("RESEARCH_MODEL_CASSETTE", "").partition(":")
    if mode not in ("record", "replay"):
        return core(instructions, payload, **options, **attachments)
    if any(attachments.values()):
        raise ValueError("模型录音只支持纯文本调用")
    request = {"model": model_name, "reasoning_effort": reasoning_effort, "output_schema": output_schema,
               "messages": [{"role": "system", "content": instructions},
                            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}]}
    if mode == "replay":
        return _cassette_replay(path, request)
    try:
        result = core(instructions, payload, **options)
    except (ModelTransportError, InvalidModelOutput) as exc:
        _cassette_record(path, request, error=[type(exc).__name__, str(exc)])
        raise
    _cassette_record(path, request, result=result)
    return result


def png_bytes(raw):
    """The upright RGB PNG form of an uploaded image."""
    output = BytesIO()
    try:
        with Image.open(BytesIO(raw)) as original:
            ImageOps.exif_transpose(original).convert("RGB").save(output, "PNG")
    except (OSError, ValueError, Image.DecompressionBombError):
        raise ValueError("无法读取这张图片，请手动转录。") from None
    return output.getvalue()


def parse_object(answer, service):
    """A JSON object from the model's final text, with or without a code fence."""
    try:
        answer = answer.strip()
        fenced = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", answer, re.IGNORECASE | re.DOTALL)
        parsed = json.loads(fenced.group(1) if fenced else answer)
    except (ValueError, AttributeError):
        parsed = None
    if not isinstance(parsed, dict):
        raise InvalidModelOutput(f"{service} 未返回有效的 JSON 对象。")
    return parsed


IMAGE_TRANSCRIPTION_RULES = (
    "Transcribe only visible research text in its original language. Preserve titles, notes, units, dates, signs and digits. "
    "Represent data in every table and statistical chart as a Markdown table, including bar, line, pie, "
    "and scatter charts. Include a header row, a Markdown separator row (such as | --- | --- |), "
    "and one row per category, date, or plotted observation in the original order. "
    "Use visible axis names, series names and units for column headers, and separate series into columns "
    "or identify each observation's series in its own column when appropriate. "
    "Preserve exact printed values, leave unlabelled values blank, and never estimate from chart geometry. "
    "Keep chart titles, source credits and notes outside the table. "
    "Mark unreadable text as [无法辨认]. Return an empty string if no research content is legible."
)


def transcribe_image(model, image, *, name, **settings):
    result = model('Return {"text":"..."} for the attached image. ' + IMAGE_TRANSCRIPTION_RULES,
                   {}, image=image, **settings)
    text = result.get("text")
    if not isinstance(text, str):
        raise InvalidModelOutput(f"{name} 返回的图片转录格式有误，请重试。")
    # Empty is the model's finding that nothing is legible; the researcher confirms it per image.
    return text.strip()


def transcribe_image_pair(model, first, second, *, name, **settings):
    result = model(
        'Return {"first":"...","second":"..."} for the two attached images in attachment order. '
        'Keep each transcription independent and put the text from each image only under its own key. '
        + IMAGE_TRANSCRIPTION_RULES,
        {}, images=(first, second), **settings)
    # One empty reply beside a filled one can be a merged answer, so each image is then read alone.
    if (set(result) != {"first", "second"} or not all(isinstance(text, str) for text in result.values())
            or bool(result["first"].strip()) != bool(result["second"].strip())):
        raise InvalidModelOutput(f"{name} 返回的双图转录不完整。")
    return result["first"].strip(), result["second"].strip()
