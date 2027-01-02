"""金轩写作的 Streamlit 界面。"""
from base64 import b64encode
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import partial
from pathlib import PurePosixPath
from time import monotonic, time
import json
import html
import os
import re
import sqlite3
import sys
from uuid import uuid4

import streamlit as st
from filelock import Timeout

from research_app import archive, chatgpt, host, transcription, library_admin, library_host, library_ingest, library_projects, library_publish, library_transfer, search, storage

from research_app import jobs as jobs_mod
from research_app import projects as projects_mod
from research_core import common
from research_core import analyze
from research_core import increments
from research_core import ingest
from research_core import document
from research_core.document.review import review_positions, without_internal, without_review_locations
from research_core.document.syntax import NOTE
from research_app.stages import analysis as analysis_mod
from research_app.stages import selection as selection_mod
from research_app.stages.synthesis import context as context_mod
from research_app.stages.synthesis import collaboration as collaboration_mod
from research_core import retrieve, report
from research_core import validate
from research_app import intake as intake_mod, references as references_mod

route = st.session_state.get("route", "home")
if route in {"home", "new"} or route.startswith("shared-project/"):
    st.session_state.pop("library_return_project", None)
if not route.startswith("shared-project/") and (previous_step := st.session_state.pop("active-project-step-key", None)):
    st.session_state.pop(previous_step, None)
in_project = route.startswith(("intake/", "shared-project/"))
st.set_page_config(page_title="金轩写作", layout="wide",
                   initial_sidebar_state="collapsed" if in_project else
                   "auto" if route in {"shared-library", "shared-intake"} else "expanded")

BRAND_IMAGE = jobs_mod.ROOT / "assets" / "jinxuan-brand.webp"

SIDEBAR_STYLE = """
<style>
[data-testid="stSidebar"] {
    background: #f1f5fa;
    border-right: 1px solid #dfe7ef;
}
[data-testid="stSidebarHeader"] { padding: .55rem .8rem .25rem; }
[data-testid="stSidebarUserContent"] { padding: .35rem 1rem 1.25rem; }
.jinxuan-brand {
    display: block;
    width: 14rem;
    max-width: 100%;
    height: auto;
    aspect-ratio: 2.65;
    object-fit: cover;
    object-position: center 52%;
    margin: 0 auto .65rem;
}
.jinxuan-brand-divider {
    height: 0;
    margin: 0;
    border: 0;
    border-top: 1px solid #d8e3ec;
}
:is(.st-key-jinxuan-nav, .st-key-jinxuan-nav-library) [data-testid="stVerticalBlock"] { gap: .4rem; }
:is(.st-key-jinxuan-nav, .st-key-jinxuan-nav-library) button {
    justify-content: flex-start;
    min-height: 2.45rem;
    padding: .35rem .7rem;
    border-radius: .5rem;
}
:is(.st-key-jinxuan-nav, .st-key-jinxuan-nav-library) button[kind="secondary"] {
    background: #e6f0f9;
    border-color: transparent;
    color: #1a5284;
    font-weight: 600;
}
:is(.st-key-jinxuan-nav, .st-key-jinxuan-nav-library) button[kind="secondary"]:hover { background: #dfeaf6; }
:is(.st-key-jinxuan-nav .st-key-nav-home, .st-key-jinxuan-nav-library .st-key-nav-shared-library) button[kind="secondary"] {
    background: #dbe9f7;
    border-color: #b9d1e8;
}
[data-testid="stMainBlockContainer"]:has(.st-key-shared-catalog) {
    padding-top: 3rem;
}
[data-testid="stMainBlockContainer"]:has(.st-key-project-interface) { padding: 2.75rem clamp(1rem, 5vw, 5rem) 4rem; }
/* The project page starts below the 60px top bar. Its entry script (a zero-height element) is taken out of
   the flow, so the page sits at the same place on first render and after any interaction. */
[data-testid="stMainBlockContainer"]:has([class*="st-key-project-menu-"]) { padding-top: 3.75rem; }
[data-testid="stMainBlockContainer"]:has([class*="st-key-project-menu-"]) > [data-testid="stVerticalBlock"] > [data-testid="stElementContainer"]:has(> [data-testid="stHtml"] > script) { display: none; }
/* Wide screens: the project pages (steps, selects, AI settings) stop at a readable width; 1280 is unchanged. */
.st-key-project-interface { width: 100%; max-width: 68rem; margin-inline: auto; }
.st-key-project-create { width: 100%; max-width: 55rem; margin-inline: auto; }
.st-key-project-interface h2 { font-size: 1.65rem; padding-block: .15rem .6rem; }
.st-key-project-interface [data-testid="stElementContainer"]:has([data-testid="stHeading"] h3) { margin-bottom: 1.1rem; }
/* One secondary button style for the whole main area: white fill, blue outline. */
[data-testid="stMainBlockContainer"] button[kind="secondary"] {
    background: #fff; color: #1a5284; border: 1px solid #b9d1e8;
}
[data-testid="stMainBlockContainer"] button[kind="secondary"]:hover { background: #f1f5fa; border-color: #1a5284; }
/* A disabled primary action stays recognisably the primary one: same blue, only faded. */
[data-testid="stMainBlockContainer"] button[kind="primary"]:disabled {
    background: #1a5284; border-color: #1a5284; color: #fff; opacity: .4;
}
.st-key-project-interface h3 { font-size: 1.25rem; padding-block: .15rem; }
.st-key-project-interface [data-testid="stText"] { white-space: pre-wrap; overflow-wrap: anywhere; }
.project-field { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.project-field strong { margin-inline-end: .65rem; }
.st-key-project-reselect button { text-decoration: underline; text-underline-offset: .2em; }
.st-key-project-ai-settings { width: max-content; max-width: 100%; }
.project-list-question {
    margin: 0; color: #46596d; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.project-list-name { margin: 0 0 .25rem; line-height: 1.3; overflow-wrap: anywhere; }
[class*="st-key-project-card-"] [data-testid="stHtml"] { min-width: 0; }
[class*="st-key-project-card-"] { border-bottom: 1px solid #dce4ec; padding-block: .8rem; }
[class*="st-key-shared-open-"] button { white-space: nowrap; }
:is([class*="st-key-list-menu-"], [class*="st-key-project-menu-"]) [data-testid="stPopoverButton"] [data-testid="stIconMaterial"] {
    display: none;
}
.st-key-project-steps button { white-space: nowrap; }
.st-key-project-steps { border-bottom: 1px solid #dce4ec; padding-bottom: .45rem; }
@media (min-width: 641px) {
    .st-key-project-steps [data-testid="stColumn"]:not(:last-child) { position: relative; }
    .st-key-project-steps [data-testid="stColumn"]:not(:last-child)::after {
        content: "→"; position: absolute; top: 50%; right: .15rem;
        transform: translateY(-50%); color: #61788c; pointer-events: none;
    }
}
:is(.st-key-project-step-active-1, .st-key-project-step-active-2, .st-key-project-step-active-3) button {
    color: #1a5284; background: #e6f0f9; font-weight: 700;
}
.st-key-shared-catalog h1 {
    font-size: 2rem;
    padding-block: .2rem;
}
.st-key-completed-intake-banner {
    background: #eef8f3;
    border: 1px solid #d5e9df;
    border-radius: .6rem;
    padding: .65rem .85rem;
}
/* Pages with a pinned action bar start higher, so the first 720px screen keeps the last form control clear of it. */
[data-testid="stMainBlockContainer"]:has(:is(.st-key-intake-review-actions, .st-key-intake-submit)) {
    padding-top: 2.5rem;
}
/* Scrolling a control into view (focus, click, keyboard) stops above the pinned bar instead of under it. */
[data-testid="stMain"]:has(:is(.st-key-intake-review-actions, .st-key-intake-submit)) {
    scroll-padding-bottom: 6rem;
}
[data-testid="stLayoutWrapper"]:has(> :is(.st-key-intake-review-actions, .st-key-intake-submit)) {
    position: sticky;
    bottom: 0;
    z-index: 20;
    background: #fff;
}
/* A short fade above the pinned bar, so content passing under it is not cut off by a hard edge. */
[data-testid="stLayoutWrapper"]:has(> :is(.st-key-intake-review-actions, .st-key-intake-submit))::before {
    content: "";
    position: absolute;
    left: 0;
    right: 0;
    bottom: 100%;
    height: 12px;
    background: linear-gradient(to bottom, rgba(255, 255, 255, 0), #fff);
    pointer-events: none;
}
/* With the AI panel open the form is long: the bar stops being pinned and follows the form, so it never hides the login buttons. */
[data-testid="stMainBlockContainer"]:has(.st-key-intake-ai-settings details[open]) [data-testid="stLayoutWrapper"]:has(> .st-key-intake-submit) {
    position: static;
}
[data-testid="stMainBlockContainer"]:has(.st-key-intake-ai-settings details[open]) [data-testid="stLayoutWrapper"]:has(> .st-key-intake-submit)::before {
    display: none;
}
:is(.st-key-intake-review-actions, .st-key-intake-submit) {
    border-top: 1px solid #dce4ec;
    padding: .65rem 0;
}
.st-key-intake-publish-actions button[kind="tertiary"] {
    color: #1a5284;
    text-decoration: underline;
    text-underline-offset: .2em;
}
</style>
"""

LABELS = {"author": "作者 / 机构", "date": "发布日期", "title": "标题", "publisher": "发布方",
          "container": "期刊 / 容器", "doi": "DOI", "url": "原始网址", "volume": "卷",
          "issue": "期", "pages": "页码", "report_number": "报告编号", "version": "版本",
          "isbn": "ISBN", "editors": "编者"}
GENERAL_SOURCE_FIELDS = ("title", "author", "date", "publisher")
SOURCE_FORMS = {
    "book": ("图书", (*GENERAL_SOURCE_FIELDS, "version"), ("isbn", "doi", "url"),
             {"title": "书名", "date": "出版日期", "publisher": "出版社", "version": "版次"}),
    "journal_article": ("期刊", ("title", "author", "date", "container", "volume", "issue", "pages"),
                        ("doi", "url"), {"title": "文章标题", "container": "刊名"}),
    "report": ("报告", (*GENERAL_SOURCE_FIELDS, "report_number"), ("version", "doi", "url"),
               {"title": "报告标题", "publisher": "发布机构"}),
    "chapter": ("图书章节", ("title", "author", "date", "container", "editors", "pages", "publisher"),
                ("version", "isbn", "doi", "url"),
                {"title": "章节标题", "container": "书名", "publisher": "出版社", "version": "版次"}),
    "webpage": ("网页", (*GENERAL_SOURCE_FIELDS, "url"), (),
                {"title": "网页标题", "publisher": "网站名称"}),
    "other": ("其他", GENERAL_SOURCE_FIELDS, tuple(field for field in host.FIELDS if field not in GENERAL_SOURCE_FIELDS), {}),
}
PHASES = {
    "bibliography_queued": "AI 正在提取资料信息",
    "bibliography_review": "信息核对",
    "retrieve_queued": "正在提取并校验相关信息",
    "new": "待查找相关信息",
    "evidence_review": "相关信息已就绪",
    "synthesis_queued": "正在生成并校验综合稿",
    "draft_review": "待复核综合稿",
    "publish_queued": "正在生成交付文件",
    "published": "已交付",
    "analysis_explore_queued": "正在发现分析方向",
    "analysis_focus_queued": "正在收敛研究问题",
    "analysis_review": "待确认研究问题",
    "analysis_execute_queued": "正在分析及反向审查",
    "analysis_published": "情报分析已交付",
    "analysis_search_queued": "正在搜索公开资料",
    "analysis_web_queued": "正在获取并验收网页",
    "selection_queued": "AI 正在逐项审查共享资料中的相关信息",
    "blocked": "已暂停",
}
RUNNING = jobs_mod.JOBS.keys() | {library_projects.SELECTION_JOB}
AI_RUNNING = jobs_mod.AI_JOBS | {library_projects.SELECTION_JOB}
METHODS = {"thematic": "按主题", "chronological": "按时间", "comparative": "比较",
           "viewpoint": "观点", "mechanism": "机制", "theoretical": "理论"}
AI_LABELS = {"chatgpt": "OpenAI · ChatGPT 订阅", "claude": "Anthropic · Claude 订阅", "deepseek": "DeepSeek API"}
# Product name, CLI and subscription account of each subscription service.
SUBSCRIPTION_NAMES = {"chatgpt": ("ChatGPT", "Codex CLI", "Codex 所登录 ChatGPT 账号", "Codex"),
                      "claude": ("Claude", "Claude Code CLI", "Claude Code 所登录 Claude 账号", "Claude")}
EFFORT_LABELS = {"none": "关闭", "low": "低", "medium": "中", "high": "高", "xhigh": "很高", "max": "最高"}


def effort_label(effort):
    return EFFORT_LABELS[effort]


@st.cache_resource
def cached_background_worker(workflow_version):
    # Streamlit hashes this argument to invalidate the cached worker on version changes.
    return jobs_mod.BackgroundWorker()


def background_worker():
    return cached_background_worker(jobs_mod.WORKER_VERSION)


def project_provider(state):
    provider = state["provider"]
    if provider not in projects_mod.AI_PROVIDERS or (provider in projects_mod.SUBSCRIPTIONS and not chatgpt.local_mode()):
        raise ValueError("当前环境不支持项目保存的 AI 服务，不会自动切换。")
    return provider


def valid_key(key):
    return bool(key) and all(33 <= ord(char) <= 126 for char in key)


def credential_secret():
    if not chatgpt.local_mode():
        return temporary_workspace().secret
    if sys.platform == "win32":
        return None
    secret = os.environ.get("RESEARCH_LOCAL_KEY", "").strip()
    if not secret:
        raise ValueError("非 Windows 本地开发须设置 RESEARCH_LOCAL_KEY 以保护项目密钥。")
    return secret


def library_key_folder():
    # Local credentials stay on the machine.
    folder = shared_root() / ".credentials"
    folder.mkdir(exist_ok=True)
    return folder


def shared_deepseek_key():
    """Cloud deployments may provide a server key; user credentials stay in their workspace."""
    if shared_online():
        return config_value("RESEARCH_DEEPSEEK_API_KEY") or None
    try:
        return projects_mod.read_project_key(library_key_folder(), credential_secret())
    except (ValueError, OSError, Timeout):
        return None


def save_deepseek_key(key, folder=None):
    secret = credential_secret()
    if folder is not None:
        projects_mod.save_project_key(folder, key, secret)
    if not shared_online():
        projects_mod.save_project_key(library_key_folder(), key, secret)


def credential(provider, folder):
    if provider == "deepseek":
        try:
            if not shared_online() and (key := shared_deepseek_key()):
                return key
            return projects_mod.read_project_key(folder, credential_secret()) or shared_deepseek_key()
        except (ValueError, OSError, Timeout):
            return None


def subscription_quota_help(provider):
    name, _, account, usage = SUBSCRIPTION_NAMES[provider]
    return (f"每次 AI 调用都会消耗这台电脑上 {account}的订阅额度，与该账号的其他 {usage} 用量共用。"
            "资料越多调用越多。额度用完时可等待恢复后继续，或切换 AI 服务。")


@st.cache_data(ttl=30, show_spinner=False)
def subscription_login_error(provider):
    try:
        projects_mod.AI_PROVIDERS[provider].check_login()
    except ValueError as exc:
        return str(exc)
    return None


def subscription_connection(provider, location):
    """Show the login warning when login is needed, otherwise the quota note; never both."""
    name, cli = SUBSCRIPTION_NAMES[provider][:2]
    st.caption(f"通过 {cli} 使用 {name} 订阅。")
    if error := subscription_login_error(provider):
        st.warning(error)
    else:
        st.info(subscription_quota_help(provider))
    subscription_login_actions(provider, location)


def subscription_login_actions(provider, location):
    """Open and check the subscription login; the caller decides which single box states why."""
    name = SUBSCRIPTION_NAMES[provider][0]
    service = projects_mod.AI_PROVIDERS[provider]
    with st.container(horizontal=True, gap="small"):
        login = st.button(f"打开 {name} 登录", key=f"{provider}-login-{location}")
        check = st.button(f"检查 {name} 登录", key=f"{provider}-check-{location}")
    if login:
        try:
            service.start_browser_login()
        except ValueError as exc:
            st.warning(str(exc))
        else:
            st.caption(f"请在浏览器完成登录，再点击「检查 {name} 登录」。")
    if check:
        try:
            with st.spinner(f"正在检查 {name} 登录……", show_time=True):
                service.check_login()
        except ValueError as exc:
            st.warning(str(exc))
        else:
            subscription_login_error.clear()
            st.session_state["notice"] = f"{name} 登录已确认。"
            st.rerun()


def sidebar():
    with st.sidebar:
        brand = b64encode(BRAND_IMAGE.read_bytes()).decode("ascii")
        st.html(SIDEBAR_STYLE +
                f'<img class="jinxuan-brand" src="data:image/webp;base64,{brand}" alt="金轩写作">'
                '<hr class="jinxuan-brand-divider">')
        library = route in {"shared-library", "shared-intake"} or route.startswith("intake/")
        with st.container(key="jinxuan-nav-library" if library else "jinxuan-nav"):
            for label, page, key in (
                    ("研究项目", "home", "nav-home"),
                    (library_label(), "shared-library", "nav-shared-library")):
                st.button(label, key=key, width="stretch",
                          on_click=st.session_state.update, kwargs={"route": page})
        if shared_online():
            st.caption("临时研究工作区：会话失效或服务重启可能丢失数据，请及时下载结果。")
            with st.popover("结束并清理工作区"):
                st.warning("此操作将删除本会话的临时资料、项目和成果。")
                confirmed = st.checkbox("确认已保存所需结果", key="confirm-workspace-clear")
                if st.button("确认清理", disabled=not confirmed, key="clear-workspace"):
                    workspace = temporary_workspace()
                    worker = background_worker()
                    with worker.lock:
                        busy = any(workspace.root in folder.parents for folder in worker.running)
                    if busy:
                        st.warning("研究任务仍在运行，完成后方可清理。")
                    else:
                        try:
                            workspace.close()
                        except (ValueError, OSError) as exc:
                            st.warning(str(exc))
                        else:
                            st.session_state.clear()
                            st.rerun()


def submit_job(folder, key, state):
    """Run the queued job in the background; the status panel polls the saved state."""
    if state.get("shared_library"):
        work = partial(library_projects.execute_job, shared_root(), folder.name, state["revision"], api_key=key)
    else:
        work = partial(jobs_mod.work_once, folder, key, state["revision"])
    if shared_online():
        work = temporary_workspace().retain(work)
    background_worker().submit(folder, work)


def shared_write_warning(exc):
    st.warning("后台仍在处理，请稍后重试。" if isinstance(exc, Timeout) else str(exc))


def queue_shared(folder, key, queue, *args):
    try:
        state = queue(shared_root(), folder.name, *args)
    except (ValueError, OSError, Timeout) as exc:
        shared_write_warning(exc)
        return
    if state["phase"] in RUNNING:
        submit_job(folder, key, state)
    save_and_rerun()


def transition(folder, state, phase, *, resume_key=None, on_saved=None, **changes):
    provider = project_provider(dict(state, **changes))
    key = resume_key or credential(provider, folder)
    if phase in AI_RUNNING:
        if provider == "deepseek" and not key:
            project_key_dialog(folder)
            return
        if provider == "deepseek" and resume_key is None and not deepseek_preflight(key):
            return
    if state.get("shared_library"):
        queue_shared(folder, key, partial(library_projects.queue_job, **changes), state["revision"], phase)
        return
    try:
        jobs_mod.mutate(folder, state["revision"], state["phase"], phase=phase, **changes)
    except (ValueError, Timeout) as exc:
        st.warning(str(exc) if isinstance(exc, ValueError) else "后台仍在处理，请稍后重试。")
    else:
        if phase in jobs_mod.JOBS:
            submit_job(folder, key, dict(state, revision=state["revision"] + 1))
        if on_saved:
            on_saved()
        st.rerun()


def active_project(folder):
    state = projects_mod.read_project(folder)
    if state is None:
        st.session_state["route"] = "shared-library"
        st.rerun()
    return state


RETRIEVAL_STEPS = {
    "pending": "等待提取", "blocked": "资料解析待处理", "load": "读取已解析原文",
    "first_pass": "首轮信息提取", "first_reused": "恢复本批已完成的首轮结果",
    "first_missing": "首轮补查遗漏的原文块", "second_pass": "原文复查及修正",
    "extract_timeout_split": "首轮提取超时，分段补跑", "review_timeout_split": "原文复查超时，分段补跑",
    "second_missing": "第二轮补查遗漏的原文块", "validate_batch": "校验引文、数值及出处",
    "submit": "验收本份资料的相关信息", "reused": "已复用通过校验的相关信息", "done": "本次相关信息校验完成",
}


def retrieval_batch_status(progress):
    label = RETRIEVAL_STEPS.get(progress["stage"], "处理中")
    if progress.get("missing"):
        label += f" · {progress['missing']} 块待补查（第 {progress['attempt']} 次）"
    if progress.get("split_blocks"):
        label += f" · {progress['split_blocks']} 个原文块，正在处理第 {progress['split_part']} / 2 组"
    return label


def retrieval_batch_table(document, *, paused):
    verified = set(document["verified_batches"])
    failed = set(document["failed_batches"])
    settled = verified | failed
    active = {row["batch"]: row for row in document["active_batches"] if row["batch"] not in settled}
    queued = len(document["batch_ranges"]) - len(active) - len(settled)
    parts = []
    if active:
        parts.append(f"{len(active)} 批{'已暂停' if paused else '处理中'}")
    if queued:
        parts.append(f"{queued} 批{'待继续' if paused else '排队'}")
    if failed:
        parts.append(f"{len(failed)} 批需处理")
    st.caption(f"共 {document['blocks']} 个原文块 · " + " · ".join(
        [f"分 {document['batches']} 批处理", *parts]))
    completed, total = document["completed_batches"], document["batches"]
    st.progress(completed / total, text=f"已校验 {completed} / {total} 批")
    rows = []
    for row in document["batch_ranges"]:
        number = row["batch"]
        if number in failed:
            step = "提取未通过"
        elif number in active:
            step = retrieval_batch_status(active[number])
            if paused:
                step = "暂停于" + step
        elif number in verified:
            step = "已校验"
        else:
            step = "待继续" if paused else "等待处理"
        rows.append(f'<tr><th scope="row">第 {number} 批</th>'
                    f'<td>{row["block_start"]}–{row["block_end"]}</td><td>{html.escape(step)}</td></tr>')
    st.html('<div class="retrieval-batches"><table aria-label="提取批次">'
            '<thead><tr><th scope="col">批次</th><th scope="col">原文块</th>'
            '<th scope="col">当前步骤</th></tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>')


def retrieval_document_progress(name, document, *, paused):
    if "batch_ranges" in document:
        if document["stage"] == "done":
            st.caption(RETRIEVAL_STEPS["done"])
        if document["batches"]:
            retrieval_batch_table(document, paused=paused)
        return

    # Older in-progress snapshots only record the identities of active batches.
    if document["stage"] == "batches":
        completed, total = document["completed_batches"], document["batches"]
        st.progress(completed / total if total else 1.0, text=f"已校验 {completed} / {total} 批")
    for progress in document.get("active_batches", [document]):
        detail = [name]
        if "batch" in progress:
            detail.append(f"第 {progress['batch']} / {progress['batches']} 批")
            detail.append(f"原文块 {progress['block_start']}–{progress['block_end']} / {progress['blocks']}")
        detail.append(retrieval_batch_status(progress))
        st.text(" · ".join(detail))


def retrieval_progress(state):
    counts = state.get("progress") or {}
    stage = counts.get("stage")
    if stage == "web":
        st.caption("正在根据项目资料识别信息缺口、搜索和核对网页正文。")
        return
    if stage == "plan":
        st.caption("正在检查资料是否可读取，并查找可复用的检索结果。")
    elif stage == "finish":
        if state["phase"] == "blocked":
            st.caption("相关信息验收未完成。")
    if counts.get("total", 0) > 1:
        st.progress(counts["done"] / counts["total"],
                    text=f"已验收 {counts['done']} / {counts['total']} 份资料")
    names = {row["source"]: row["label"] for row in state["sources"]}
    st.html("""<style>
    .retrieval-batches { overflow-x: auto; }
    .retrieval-batches table { width: 100%; margin: 0; border-collapse: collapse; }
    .retrieval-batches th, .retrieval-batches td {
        padding: .48rem .7rem; text-align: left; border: 0;
        border-bottom: 1px solid rgba(128, 128, 128, .25);
    }
    .retrieval-batches thead { background: rgba(128, 128, 128, .08); }
    .retrieval-batches th:first-child, .retrieval-batches td:nth-child(2) { white-space: nowrap; }
    </style>""")
    multi = len(names) > 1
    for source, document in counts.get("documents", {}).items():
        name = names.get(source, source)
        paused = state["phase"] == "blocked"
        if multi and "batch_ranges" in document:
            with st.expander(name, expanded=document["stage"] == "batches"):
                retrieval_document_progress(name, document, paused=paused)
        else:
            if "batch_ranges" in document:
                st.text(name)
            retrieval_document_progress(name, document, paused=paused)
    if not counts.get("documents") and len(names) == 1:
        st.text(next(iter(names.values())))


def shared_state(project_id):
    with closing(storage.open_library(shared_root() / "research.db")) as db:
        return library_projects.read_state(db, project_id)


@st.fragment(run_every=3)
def live_status(folder, key, shared=False):
    state = shared_state(folder.name) if shared else active_project(folder)
    if state["phase"] not in RUNNING:
        st.rerun()
    # Resubmitting is idempotent and resumes a queued job after an app restart.
    submit_job(folder, key, state)
    finishing = state["phase"] == "retrieve_queued" and (state.get("progress") or {}).get("stage") == "finish"
    st.info("正在验收相关信息并生成报告" if finishing else PHASES[state["phase"]])
    if progress := background_worker().progress(folder):
        minutes, seconds = divmod(int(monotonic() - progress.started), 60)
        total = state.get("model_calls", 0) + progress.calls
        st.caption(f"已运行 {minutes} 分 {seconds:02} 秒 · 本次 {progress.calls} 次 AI 调用 · 累计 {total} 次 · "
                   "关闭页面不会中断任务，完成后状态自动更新")
        if progress.step:
            st.caption(f"当前步骤 · {progress.step}")
        st.caption(f"已复用 {progress.reused} 个已保存步骤")
    if state["phase"] in {"bibliography_queued"}:
        done, total = len(state["books"]), len(state["sources"])
        if total:
            st.progress(done / total, text=f"已处理 {done} / {total} 份资料")
    elif state["phase"] == "retrieve_queued":
        retrieval_progress(state)


INTAKE_STEPS = ("添加资料", "核对资料", "提取信息", "确认入库")


def intake_header(title, step, *, batch=None, running=False, partial=False):
    with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center",
                      gap="small", key="intake-navigation"):
        st.button(f"← {library_label()}", on_click=st.session_state.update, kwargs={"route": "shared-library"},
                  help="返回后，已经启动的处理会继续在后台运行。" if running else None)
        if batch is not None and st.button("放弃本批", disabled=running,
                                          help="请等当前处理结束后再放弃。" if running else None):
            confirm_discard_batch(batch, partial=partial)
    st.title(title)
    with st.container(horizontal=True, gap="small", vertical_alignment="center"):
        for index, label in enumerate(INTAKE_STEPS, 1):
            if index > 1:
                st.caption("→", width="content")
            st.badge(f"{index} {label}", icon=":material/check:" if index < step else None,
                     color="green" if index < step else "blue" if index == step else "gray")


def localize_uploader(key, limit_bytes):
    # Localize the built-in controls until the uploader exposes a locale option.
    script = r"""
    <style>
    .st-key-__KEY__ [data-testid="stFileChipName"][title] {
        font-size: 0;
        min-width: 0;
        max-width: 100%;
        overflow: visible;
        text-overflow: clip;
        white-space: normal;
        overflow-wrap: anywhere;
    }
    .st-key-__KEY__ [data-testid="stFileChipName"][title]::after {
        content: attr(title);
        font-size: .875rem;
    }
    </style>
    <script>
    requestAnimationFrame(() => {
        const root = document.querySelector(".st-key-__KEY__");
        if (!root || root.dataset.localized) return;
        root.dataset.localized = "true";
        const text = new Map([
            ["Upload", "上传文件"],
            ["Upload directories", "上传文件夹"],
            ["Drag and drop directories here", "将文件夹拖到这里"],
            ["Drag and drop files here", "将文件拖到这里"],
            ["Drag and drop a file here", "将文件拖到这里"],
        ]);
        const translate = () => {
            const zone = root.querySelector('[data-testid="stFileUploaderDropzone"]');
            if (!zone) return;
            const nodes = document.createTreeWalker(zone, NodeFilter.SHOW_TEXT);
            for (let node = nodes.nextNode(); node; node = nodes.nextNode()) {
                const original = node.nodeValue;
                const translated = text.get(original)
                    ?? original.replace(/^[\d.]+MB per file$/, "每份最多 __LIMIT__ MiB")
                               .replace(/^ • .+$/, "");
                if (translated !== original) node.nodeValue = translated;
            }
            const input = zone.querySelector('input[type="file"]');
            if (input && input.getAttribute("aria-label") === "file upload") {
                input.setAttribute("aria-label", zone.getAttribute("aria-label"));
            }
            for (const alert of root.querySelectorAll('[data-testid="stFileChip"] [role="alert"]')) {
                const original = alert.textContent;
                const name = alert.closest('[data-testid="stFileChip"]')
                    .querySelector('[data-testid="stFileChipName"]')?.getAttribute("title") ?? "";
                if (/^Error: .+ files? (?:are|is) not allowed\.$/.test(original)) {
                    alert.textContent = /\.(doc|xls)$/i.test(name)
                        ? "请另存为 .docx / .xlsx 后再上传。"
                        : "不支持此文件格式，请按下方的支持格式重新上传。";
                } else if (/^Error: File must be .+ or smaller\.$/.test(original)) {
                    alert.textContent = "超过单份 __LIMIT__ MiB 的大小限制。";
                }
            }
        };
        new MutationObserver(translate).observe(root, {
            childList: true, subtree: true, characterData: true
        });
        translate();
    });
    </script>
    """
    st.html(script.replace("__KEY__", key).replace("__LIMIT__", str(limit_bytes // (1024 * 1024))),
            unsafe_allow_javascript=True)


def intake_upload():
    with st.container(key="intake-upload", gap="small"):
        mode = st.segmented_control("上传方式", ("选择文件", "选择文件夹"), default="选择文件",
                                    required=True, label_visibility="collapsed", key="project-upload-mode")
        directory = mode == "选择文件夹"
        files = st.file_uploader(mode, type=list(projects_mod.FORMATS),
                                 accept_multiple_files="directory" if directory else True,
                                 key="project-folder" if directory else "project-files",
                                 max_upload_size=projects_mod.MAX_SOURCE_BYTES // (1024 * 1024),
                                 label_visibility="collapsed")
        st.caption(f"每批最多 {projects_mod.MAX_PROJECT_SOURCES} 份，合计不超过 "
                   f"{projects_mod.MAX_PROJECT_BYTES // (1024 * 1024)} MiB。")
        st.caption(projects_mod.FORMAT_HINT + projects_mod.LEGACY_OFFICE_HINT)
        localize_uploader("intake-upload", projects_mod.MAX_SOURCE_BYTES)
    return files


def intake_web_url():
    if chatgpt.local_mode():
        with st.expander("公开资料搜索"):
            with st.form("shared-public-search"):
                query = st.text_input("公开搜索词（不得包含私有资料）")
                approved = st.checkbox("确认仅发送上述公开搜索词")
                search_public = st.form_submit_button("搜索公开资料")
            if search_public and not approved:
                st.warning("请先勾选「确认仅发送上述公开搜索词」。")
            elif search_public:
                state = dict(online=True, provider="chatgpt", analysis_web_query=query,
                             ai_settings=projects_mod.resolve_ai_settings("chatgpt"), analysis_return_phase="intake")
                try:
                    analysis_mod.analysis_search_job(None, state, None)
                    st.session_state["public_leads"] = state["analysis_web_results"]
                except (ValueError, OSError, RuntimeError) as exc:
                    st.error(str(exc))
            for index, lead in enumerate(st.session_state.get("public_leads", [])):
                st.write(lead["title"], lead["url"], lead["reason"])
                st.button("填入网页地址", key=f"public-lead-{index}",
                          on_click=st.session_state.update,
                          kwargs={"intake-url": lead["url"], "intake-url-approved": False})
    url = st.text_input("公开 HTTPS 网页地址", key="intake-url",
                        on_change=st.session_state.update, kwargs={"intake-url-approved": False})
    approved = st.checkbox("确认获取该公开网页", key="intake-url-approved")
    return url, approved


def selected_ai_settings(scope, providers, current=None):
    """The service, model and effort currently chosen in the controls of `scope`; before the first render the
    run's own `current` (provider, settings) if given, else the defaults."""
    kept = current if current and current[0] in providers else None
    provider = st.session_state.get(f"{scope}-provider", kept[0] if kept else providers[0])
    service = projects_mod.AI_PROVIDERS[provider]
    own = kept[1] if kept and kept[0] == provider else {}
    return provider, dict(model_name=st.session_state.get(f"{scope}-{provider}-model", own.get("model_name", service.MODEL)),
                          reasoning_effort=st.session_state.get(f"{scope}-{provider}-effort",
                                                                own.get("reasoning_effort", service.DEFAULT_REASONING_EFFORT)))


def ai_settings_fields(scope, providers, *, current=None, on_change=None):
    """The one set of AI controls used by every page: service, model and reasoning effort."""
    provider = st.selectbox("AI 服务", providers, format_func=AI_LABELS.get, key=f"{scope}-provider",
                            index=providers.index(current[0]) if current and current[0] in providers else 0,
                            on_change=on_change)
    service = projects_mod.AI_PROVIDERS[provider]
    defaults = current[1] if current and provider == current[0] else projects_mod.resolve_ai_settings(provider)
    model_col, effort_col = st.columns(2)
    model = model_col.selectbox("AI 模型", service.MODELS, index=service.MODELS.index(defaults["model_name"]),
                                key=f"{scope}-{provider}-model", on_change=on_change)
    effort = effort_col.selectbox("推理强度", service.REASONING_EFFORTS,
                                  index=service.REASONING_EFFORTS.index(defaults["reasoning_effort"]),
                                  format_func=effort_label, key=f"{scope}-{provider}-effort", on_change=on_change)
    return provider, dict(model_name=model, reasoning_effort=effort)


def ai_attention(provider, has_key):
    """Whether the connection needs the researcher: DeepSeek without a key, a subscription not logged in."""
    return not has_key if provider == "deepseek" else bool(subscription_login_error(provider))


def available_providers():
    return ["chatgpt", "claude", "deepseek"] if chatgpt.local_mode() else ["deepseek"]


@contextmanager
def ai_settings_panel(scope, *, key, has_deepseek_key=True, current=None, attention=None, connection=True,
                      on_change=None):
    """One-line summary with 「更改」; opens by itself only when the connection needs attention.

    A paused run passes its own `current` settings and `connection=False`: its pause notice and login entry
    already say what is wrong, so the panel neither opens by itself nor repeats the subscription connection block."""
    providers = available_providers()
    provider, settings = selected_ai_settings(scope, providers, current)
    summary = service_summary(provider, settings["model_name"], settings["reasoning_effort"])
    if attention is None:
        attention = ai_attention(provider, has_deepseek_key)
    with st.expander(f"{summary}　更改", expanded=attention, key=key):
        provider, settings = ai_settings_fields(scope, providers, current=current, on_change=on_change)
        if provider in projects_mod.SUBSCRIPTIONS and connection:
            subscription_connection(provider, scope)
        yield provider, settings


def intake_ai_settings(saved_key):
    project_key = ""
    with ai_settings_panel("new-ai", key="intake-ai-settings", has_deepseek_key=bool(saved_key)) as (provider, settings):
        if provider == "deepseek":
            st.warning("DeepSeek 无法识别资料中的图片。若需纳入图表数据，请在提取前手动转录并保存。")
            project_key = st.text_input("DeepSeek API Key", type="password", max_chars=256,
                                        placeholder="已保存，留空即复用" if saved_key else None).strip()
            project_key = project_key or saved_key or ""
    return provider, project_key, settings


INTAKE_RECHECK = "intake-start"


def new_intake():
    with st.container(horizontal=True, horizontal_alignment="center", gap=None), \
            st.container(width=720, gap="small"):
        intake_header("添加资料", 1)
        uploads_tab, web_tab = st.tabs(["上传文件", "公开网页"], key="intake-source", on_change="rerun")
        with uploads_tab:
            uploaded = intake_upload()
        with web_tab:
            web_url, approved_url = intake_web_url()
        files = uploaded if uploads_tab.open else []
        url = web_url if web_tab.open else ""
        saved_key = shared_deepseek_key()
        provider, project_key, settings = intake_ai_settings(saved_key)
        # Pinned below the form, whatever the AI panel state; errors appear directly above the button.
        pause = st.session_state.get("intake-pause")
        pause = pause if pause and pause["provider"] == provider else None
        with st.container(key="intake-submit", gap="small"):
            problems = st.container(gap="small")
            if pause:
                # The paused start: one notice with the cause, the re-check beside the button it gates.
                problems.warning(pause["message"])
            disabled, hint = (recheck_gate(INTAKE_RECHECK, provider, balance_block=pause["kind"] == "balance",
                                           quota_block=pause["kind"] == "quota") if pause else (False, ""))
            with st.container(horizontal=True, horizontal_alignment="right", vertical_alignment="center"):
                initialize = st.button("开始处理", type="primary", disabled=disabled)
                if pause:
                    recheck_actions(INTAKE_RECHECK, provider, project_key, balance_block=pause["kind"] == "balance",
                                    quota_block=pause["kind"] == "quota")
            if hint:
                st.caption(hint)
        if initialize:
            st.session_state.pop("intake-pause", None)
            errors = projects_mod.project_input_errors("资料入库", files or ([url] if url else []))
            if web_tab.open:
                if not url:
                    errors = ["请输入公开 HTTPS 网页地址。"]
                elif not approved_url:
                    errors.append("请先确认获取该公开网页。")
            if provider == "deepseek" and not project_key:
                errors.append("请填写 DeepSeek API Key。")
            if project_key and not valid_key(project_key):
                errors.append("请输入有效的 DeepSeek API Key。")
            if errors:
                for error in errors:
                    problems.error(error)
                return
            key = project_key or None
            elapsed = None
            try:
                secret = credential_secret() if key else None
                started = int(time() * 1000)
                with st.status("正在识别书目和图表", expanded=True) as status:
                    counts = st.empty()

                    def show_progress(files_done, files_total, images_done, images_total):
                        counts.caption(f"已处理资料 {files_done}/{files_total} 份 · "
                                       f"已处理图表 {images_done}/{images_total} 张")

                    show_progress(0, 1 if url else len(files), 0, 0)
                    elapsed = st.empty()
                    elapsed.html(f"""
                    <small>已用时 <span data-intake-start="{started}">0</span> 秒</small>
                    <script>
                    requestAnimationFrame(() => {{
                        const value = document.querySelector('[data-intake-start="{started}"]');
                        if (!value) return;
                        const update = () => {{
                            value.textContent = Math.max(0, Math.floor((Date.now() - {started}) / 1000));
                        }};
                        update();
                        const timer = setInterval(() => {{
                            if (value.isConnected) update();
                            else clearInterval(timer);
                        }}, 1000);
                    }});
                    </script>""", unsafe_allow_javascript=True)
                    uploads = [(file.name, file.getvalue()) for file in files]
                    initializer = library_ingest.initialize_web_batch if url else library_ingest.initialize_batch
                    folder, duplicates = initializer(shared_root(), url or uploads,
                        provider=provider, api_key=key, credential_secret=secret, ai_settings=settings,
                        progress=show_progress)
                    if duplicates:
                        problems.warning("已跳过重复资料：" + "、".join(duplicates))
                        if folder is not None:
                            st.session_state["intake-duplicates"] = (folder.name, duplicates)
                    elapsed.caption(f"已用时 {max(0, int(time() - started / 1000))} 秒")
                    status.update(label="书目和图表识别完成", state="complete")
                    if folder is None:
                        return
            except Exception as exc:
                if elapsed is not None:
                    # Replacing the live timer is what stops it.
                    elapsed.caption(f"已用时 {max(0, int(time() - started / 1000))} 秒")
                if isinstance(exc, (host.ModelBalanceError, host.ModelQuotaError)):
                    for marker in (INTAKE_RECHECK + "-balance", INTAKE_RECHECK + "-quota"):
                        st.session_state.pop(marker, None)
                    st.session_state["intake-pause"] = dict(
                        provider=provider, message=str(exc).replace(key, "[密钥已隐藏]") if key else str(exc),
                        kind="balance" if isinstance(exc, host.ModelBalanceError) else "quota")
                    st.rerun()
                if isinstance(exc, ValueError):
                    message = str(exc)
                elif url and isinstance(exc, TimeoutError) and not isinstance(exc, Timeout):
                    message = "抓取网页超时，请稍后重试或上传可授权的原件。"
                else:
                    message = "初始化失败，请检查资料或连接后重试。"
                if key:
                    message = message.replace(key, "[密钥已隐藏]")
                problems.error(message or "初始化失败，请重试。")
                return
            if key and key != saved_key:
                # The batch's metadata calls just accepted this key; reuse it for research projects.
                save_deepseek_key(key)
            st.session_state["route"] = "intake/" + folder.name
            st.rerun()


def project_materials(folder, state):
    source_names = {row["source"]: row["label"] for row in state["sources"]}
    if not source_names:
        return None

    def source_label(source):
        book = state["books"][source]
        if not intake_mod.bibliography_ready(book):
            badge = ":orange-badge[待确认]"
        elif state["provider"] != "deepseek" and (pictures := intake_mod.pending_visuals(state, source)):
            badge = f":orange-badge[图片待核对 {len(pictures)}]"
        elif book.get("auto_confirmed"):
            badge = ":blue-badge[自动确认]"
        else:
            badge = ":green-badge[已确认]"
        return f"{source_names[source]} {badge}"

    key = f"bibliography-source-{folder.name}"
    if next_source := st.session_state.pop(f"{key}-next", None):
        st.session_state[key] = next_source
    with st.container(border=True):
        st.markdown("#### 本批资料")
        return st.radio("选择资料", list(source_names), format_func=source_label,
                        key=key, label_visibility="collapsed")


def table_frame(table):
    """Positional columns keep duplicate or empty headers editable; labels come from the header."""
    import pandas as pd

    columns = [f"column_{n}" for n in range(len(table.header))]
    config = {column: st.column_config.TextColumn(label or f"第 {n} 列", pinned=n == 1, width=150 if n == 1 else 72)
              for n, (column, label) in enumerate(zip(columns, table.header, strict=True), 1)}
    return pd.DataFrame(table.rows, columns=columns, dtype="string"), config


def edit_transcription(text, key, height="auto"):
    parts = transcription.split_transcription(text)
    if not any(isinstance(part, transcription.Table) for part in parts):
        return st.text_area("转录（保留表头、行列及单位）", value=text, key=key).strip()

    tables = [index for index, part in enumerate(parts) if isinstance(part, transcription.Table)]
    edited = []
    for index, part in enumerate(parts):
        part_key = f"{key}-{index}"
        if not isinstance(part, transcription.Table):
            label = "表格上方文字" if index < tables[0] else "表格下方文字" if index > tables[-1] else "表格之间文字"
            edited.append(st.text_area(label, value=part, key=part_key).strip())
            continue
        frame, config = table_frame(part)
        if len(part.header) > 5:
            st.caption(f"表格共 {len(part.header)} 列，较宽时可在表内左右滚动查看。")
        # A fixed height keeps a long table's header in view; a short one would only show blank rows.
        result = st.data_editor(frame, hide_index=True, num_rows="dynamic", width="stretch",
                                height="content" if height != "auto" and len(part.rows) <= 12 else height,
                                column_config=config, key=part_key)
        with st.expander("编辑表头"):
            header = tuple(st.text_input(f"第 {n} 列表头", value=label, key=f"{part_key}-header-{n}").strip()
                           for n, label in enumerate(part.header, 1))
        rows = tuple(result.fillna("").itertuples(index=False, name=None))
        edited.append(part.markdown(header, rows))
    return "\n\n".join(part for part in edited if part)


def paste_table(text, key):
    """Preview a pasted table; return the transcription with it written in only once the user confirms."""
    preview_key = f"paste-preview-{key}"
    # A stable key keeps the panel the user opened from being rebuilt (and collapsed) by the preview rerun.
    with st.expander("粘贴整张表格", key=f"paste-panel-{key}"):
        st.caption("从 Excel 或网页整表复制（含表头行）后粘贴到这里，也可粘贴 Markdown 表格。"
                   "先预览按行列解析的结果，确认无误再写入转录。")
        pasted = st.text_area("粘贴的表格内容", key=f"paste-{key}")
        if st.form_submit_button("预览粘贴表格", key=f"paste-preview-button-{key}"):
            st.session_state[preview_key] = pasted
        previewed = st.session_state.get(preview_key)
        if previewed is None:
            return None
        try:
            table = transcription.parse_paste(previewed)
        except ValueError as exc:
            st.error(f"无法解析粘贴内容：{exc}")
            return None
        parts = transcription.split_transcription(text)
        tables = [index for index, part in enumerate(parts) if isinstance(part, transcription.Table)]
        st.caption(f"解析为 {len(table.header)} 列 × {len(table.rows)} 行数据。表头：{' / '.join(table.header)}")
        frame, config = table_frame(table)
        st.dataframe(frame, hide_index=True, column_config=config)
        targets = [f"替换表格 {number}（{len(parts[index].header)} 列 × {len(parts[index].rows)} 行）"
                   for number, index in enumerate(tables, 1)] + ["添加为新表格"]
        target = st.selectbox("写入位置", range(len(targets)), format_func=targets.__getitem__,
                              key=f"paste-target-{key}")
        if target < len(tables):
            original = parts[tables[target]]
            if (len(original.header), len(original.rows)) != (len(table.header), len(table.rows)):
                st.warning(f"行列数与原表不符：原表 {len(original.header)} 列 × {len(original.rows)} 行，"
                           f"粘贴的表 {len(table.header)} 列 × {len(table.rows)} 行。请确认是同一张表且没有漏行。")
        if not st.form_submit_button("确认写入转录", key=f"paste-confirm-{key}"):
            return None
        if pasted != previewed:
            st.warning("粘贴内容在预览后有改动，请先重新预览。")
            return None
    rendered = [part.markdown(part.header, part.rows) if isinstance(part, transcription.Table) else part
                for part in parts]
    written = table.markdown(table.header, table.rows)
    if target < len(tables):
        rendered[tables[target]] = written
    else:
        rendered.append(written)
    return "\n\n".join(rendered)


def source_images(folder, state, source):
    """A single session-local image cache; invalidate on source version/stat change."""
    path = folder / source
    expected = next(row["hash"] for row in state["sources"] if row["source"] == source)
    stat = path.stat()
    identity = (str(path), expected, stat.st_mtime_ns, stat.st_size)
    cached = st.session_state.get("_source_images")
    if cached is None or cached[0] != identity:
        raw = path.read_bytes()
        if common.digest(raw) != expected:
            raise ValueError("原件已变化，请重新初始化资料。")
        cached = (identity, ingest.images(raw))
        st.session_state["_source_images"] = cached
    return cached[1]


def visuals(folder, state, source, *, inline=False, items=None, wide=False):
    if not source.endswith(".docx"):
        return
    if items is None:
        items = source_images(folder, state, source)
    if not items:
        return
    saved = {entry["location"]: entry for entry in state["adapters"].get(source, {}).get("images", [])}
    with (st.container() if inline else st.expander("原图核对与转录")), st.container(
            key="image-review-" + common.digest(source.encode("utf-8")).removeprefix("sha256:")[:16]):
        # Long transcriptions scroll the image tabs away; pin them just below the fixed app header.
        st.html("""<style>
        [class*="st-key-image-review-"] [role="tablist"] {
            position: sticky; top: 3.75rem; z-index: 3; background: #fff;
        }
        [class*="st-key-image-pane-"] { position: sticky; top: 6.5rem; }
        /* Streamlit wraps a container in an element of its own height, so the wrapper is what has to stick. */
        [data-testid="stLayoutWrapper"]:has(> [class*="st-key-save-images-"]) {
            position: sticky; bottom: 4.25rem; z-index: 4; background: #fff;
        }
        [data-testid="stMain"]:has([class*="st-key-save-images-"]) { scroll-padding-bottom: 10rem; }
        </style>""")
        key = f"{folder.name}-{source}-{state['revision']}"
        drafts = {row["location"]: row for row in state["books"][source]["images"]}
        with st.form("visual-" + key, border=not inline):
            entries = []
            issues = {}
            preselected = []
            if state["provider"] == "deepseek":
                st.caption("手动转录需要纳入的信息，留空的图片不参与提取。")
            # A stable key keeps the selected image when a preview or save submit reruns the form.
            def checked(meta):
                return saved.get(meta["location"], {}).get("media_hash") == meta["media_hash"]
            pages = st.tabs([f"图片 {index + 1} · {'已核对' if checked(meta) else '待核对'}"
                             for index, (meta, _) in enumerate(items)], key="image-tabs-" + key)
            for index, (meta, raw) in enumerate(items):
                with pages[index]:
                    earlier = saved.get(meta["location"], {})
                    # Wide review puts the original beside the table; otherwise they stack as before.
                    picture, editor = st.columns([2, 3], gap="medium") if wide else (st.container(), st.container())
                    with picture:
                        with st.container(key=f"image-pane-{index}" if wide else None):
                            try:
                                st.image(raw, width="stretch")
                            except Exception:
                                st.warning("浏览器无法预览此图，请从原件打开核对。")
                            else:
                                if not wide:
                                    st.divider(gap="xxsmall")
                    with editor:
                        draft = drafts.get(meta["location"], {})
                        draft_text = draft.get("draft", "") if draft.get("media_hash") == meta["media_hash"] else ""
                        no_text = (state["provider"] != "deepseek" and draft.get("draft") == ""
                                   and draft.get("media_hash") == meta["media_hash"])
                        if no_text and not checked(meta):
                            preselected.append(str(index + 1))
                            st.caption("AI 未识别出可转录文字（无研究文字，待人工确认）。请核对原图，确认后保存。")
                        # A confirmed paste replaces the editor contents: new widget keys re-seed it from the override.
                        written_key, version_key = f"transcription-written-{key}-{index}", f"transcription-version-{key}-{index}"
                        version = st.session_state.get(version_key, 0)
                        initial = st.session_state.get(written_key, earlier.get(
                            "text", "" if state["provider"] == "deepseek" else draft_text))
                        text = edit_transcription(initial, f"{key}-text-{index}-{version}", 520 if wide else "auto")
                        written = paste_table(text, f"{key}-{index}-{version}")
                        if written is not None:
                            st.session_state[written_key] = written
                            st.session_state[version_key] = version + 1
                            st.rerun()
                        if state["provider"] == "deepseek":
                            skipped = not text
                        else:
                            preset = (earlier.get("status") == "no_research_text" if checked(meta)
                                      else no_text) and not draft_text
                            skipped = st.checkbox("该图无需录入", key=f"{key}-empty-{index}", value=preset)
                            if skipped:
                                # A box the program ticked must not swallow what was typed under it.
                                if preset and text:
                                    issues[index + 1] = ["已录入内容，但「该图无需录入」仍勾选着。"
                                                         "要保存录入内容请取消勾选；确实无需录入请清空内容。"]
                                text = ""
                            elif not text:
                                continue
                        if text:
                            issues[index + 1] = transcription.problems(text)
                        status = "no_research_text" if skipped else "transcribed"
                        if (earlier.get("media_hash") == meta["media_hash"] and earlier.get("status") == status
                                and earlier.get("text", "") == text):
                            entries.append(earlier)
                            continue
                        entry = {field: meta[field] for field in ("location", "media_hash")}
                        note = ("用户选择本次不提取图片（DeepSeek 未识别）" if state["provider"] == "deepseek"
                                else "用户已确认该图无需录入") if skipped else "用户已提交图片转录"
                        entry.update(method="visual_transcription", review_note=note, status=status)
                        if text:
                            entry["text"] = text
                        entries.append(entry)
            waiting = state["provider"] != "deepseek" and not all(checked(meta) for meta, _ in items)
            # One save submits every picture, including the tabs that were never opened.
            scope = f"一次保存全部 {len(items)} 张图片。" if waiting and len(items) > 1 else ""
            if preselected:
                scope += f"图片 {'、'.join(preselected)} 未识别出文字，已预选「该图无需录入」，不改动就按无需录入保存。"
            # The block sticks above the page's bottom bar, so what one click saves travels with the button.
            with st.container(key="save-images-" + key, gap="xsmall"):
                if scope:
                    st.caption(scope)
                submitted = st.form_submit_button("保存图片核对结果", width="stretch",
                                                  type="primary" if waiting else "secondary")
            if submitted:
                if len(entries) != len(items):
                    st.warning("请为每张图片填写转录，或勾选「该图无需录入」。")
                    return
                if any(issues.values()):
                    for number, found in issues.items():
                        if found:
                            st.error(f"图片 {number} 的转录有误，未保存：" + "；".join(found))
                    return
                digest = next(row["hash"] for row in state["sources"] if row["source"] == source)
                adapters = state["adapters"] | {source: {"source_hash": digest, "images": entries}}
                transition(folder, state, state["phase"], adapters=adapters)


def bibliography_page(folder, state):
    source_names = {row["source"]: row["label"] for row in state["sources"]}

    with st.container(key="bibliography-workspace"):
        st.html("""<style>
        .st-key-bibliography-workspace [data-testid="stRadio"] [role="radiogroup"] {
            flex-wrap: wrap;
        }
        .st-key-bibliography-workspace [data-testid="stRadio"] label {
            align-items: flex-start;
            padding: .5rem .65rem;
            border-radius: .4rem;
            max-width: 100%;
            overflow-wrap: anywhere;
        }
        .st-key-bibliography-workspace [data-testid="stRadio"] label:has(input:checked) {
            background: #e6f0f9;
            color: #1a5284;
            font-weight: 600;
        }
        .st-key-bibliography-workspace [data-testid="stCodeBlock"] pre {
            white-space: pre-wrap;
            overflow-wrap: anywhere;
        }
        .st-key-bibliography-workspace [data-testid="stExpander"] > details {
            border: 0;
        }
        .st-key-plain-source-excerpt {
            max-height: 10rem;
            overflow: auto;
        }
        @media (max-width: 1199px) {
            .st-key-bibliography-workspace [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] [class*="st-key-image-pane-"]) {
                flex-wrap: wrap;
            }
            .st-key-bibliography-workspace [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] [class*="st-key-image-pane-"]) > [data-testid="stColumn"] {
                flex: 1 1 100%;
                min-width: 0;
            }
        }
        </style>""")
        # Wide review gives the chart workspace the whole page, so it is decided before the columns exist.
        wide_key = "wide-image-review"
        chosen = (st.session_state.get(f"bibliography-source-{folder.name}-next")
                  or st.session_state.get(f"bibliography-source-{folder.name}") or next(iter(source_names), None))
        wide = bool(st.session_state.get(wide_key, True) and state["books"].get(chosen, {}).get("images"))
        if wide:
            files, original = st.columns([1, 5], gap="medium")
            metadata = st.container()
        else:
            files, original, metadata = st.columns([1, 2, 2], gap="medium")
        with files:
            source = project_materials(folder, state)
        if source is None:
            st.warning("当前项目没有资料。")
            return

        book = state["books"][source]
        if not isinstance(book.get("images"), list) or book.get("source_type") not in SOURCE_FORMS:
            st.error(f"资料核对记录不完整，请返回{library_label()}检查待处理资料；原有交付文件保留。")
            return
        key = f"{folder.name}-{source}-{state['revision']}"
        with original:
            pictures = source_images(folder, state, source) if book["images"] else []
            plain_text = PurePosixPath(source).suffix in {".txt", ".md", ".markdown", ".html", ".csv", ".json"}
            if pictures:
                with st.container(border=True):
                    title, switch = st.columns([3, 1], vertical_alignment="center")
                    title.markdown("#### 图表转录")
                    if switch.button("退出宽屏核对" if wide else "宽屏核对", key="image-review-wide-switch",
                                     type="tertiary", help="原图与转录表并排显示，便于核对；再次点击恢复。"):
                        st.session_state[wide_key] = not wide
                        st.rerun()
                    visuals(folder, state, source, inline=True, items=pictures, wide=wide)
                    completed = {entry["location"] for entry in state["adapters"].get(source, {}).get("images", [])}
                    if all(meta["location"] in completed for meta, _ in pictures):
                        st.caption("图片已全部核对")
            else:
                preview = book.get("preview", [])
                with (st.expander("原文", expanded=True) if plain_text else st.container(border=True)):
                    if plain_text:
                        if preview:
                            with st.container(key="plain-source-excerpt"):
                                st.text("\n\n".join(block["text"] for block in preview), width="stretch")
                            if book.get("preview_truncated"):
                                st.caption("仅显示抓取正文的开头部分，完整内容以已保存的网页快照为准。")
                    else:
                        st.markdown("#### 原文")
                        if preview:
                            block = st.selectbox("原文位置", preview,
                                                 format_func=lambda row: row["location"], key="preview-" + key)
                            st.text(block["text"])
                    st.download_button("下载原件", (folder / source).read_bytes, file_name=source_names[source],
                                       key="original-" + key)
        with metadata, st.container(border=True, gap="small"):
            st.markdown("#### 资料信息")
            if not any(row.get("value") for row in book["fields"].values()):
                st.caption("未识别到出版信息，可补填已知字段，其他字段可留空。",
                           help="AI 未在原件中找到可确认的标题、作者等出版信息，因此没有自动填写，也不会编造。"
                                f"点击「确认并下一份」即可继续。入库后可在{library_label()}「资料管理」中修订。")
            if state["online"] and (book["fields"].get("title") or book["fields"].get("doi")):
                if st.button("联网核对出版信息", key="lookup-" + key):
                    with st.spinner("正在联网核对出版信息……"):
                        updated = intake_mod.lookup_book(book)
                    transition(folder, state, state["phase"], books=state["books"] | {source: updated})
            note = book["note"]
            candidates = book["candidates"]
            if note and note != "没有足够的 DOI 或标题用于匹配":
                st.caption(note)
            selected = None
            if candidates:
                selected = st.selectbox("联网候选", [None, *range(len(candidates))],
                    format_func=lambda index: "保留当前资料信息" if index is None else
                    (candidates[index]["fields"].get("title", "资料信息") + " · " + candidates[index]["source"]),
                    key="candidate-" + key)
            initial = {field: row.copy() for field, row in book["fields"].items()}
            if selected is not None:
                candidate = candidates[selected]
                st.caption(f"查询时间 {candidate['checked']}")
                st.link_button("查看候选来源", candidate["source"])
                if candidate["conflicts"]:
                    fields = "、".join(LABELS[field] for field in candidate["conflicts"])
                    st.caption(f"请核对与原件不一致的字段：{fields}")
                for field, value in candidate["fields"].items():
                    if field not in initial or initial[field]["value"] != value:
                        initial[field] = dict(value=value, status="人工选择联网候选",
                                              source=candidate["source"], checked=candidate["checked"])

            kind, title = st.columns(2, gap="small")
            source_type = kind.selectbox("资料类型", list(SOURCE_FORMS),
                                         index=list(SOURCE_FORMS).index(book["source_type"]),
                                         format_func=lambda value: SOURCE_FORMS[value][0], key="source-type-" + key)
            _, source_fields, other_fields, labels = SOURCE_FORMS[source_type]
            primary_fields = ("title", "author", "date")
            extra_fields = tuple(field for field in (*source_fields, *other_fields) if field not in primary_fields)
            author, date = st.columns(2, gap="small")
            editors = [(title, ("title",)), (author, ("author",)), (date, ("date",))]
            if extra_fields:
                editors.append((st.expander("更多字段"), extra_fields))
            values = {}
            for editor, fields in editors:
                with editor:
                    for field in fields:
                        previous = initial.get(field, {})
                        provenance = f"{previous['status']} · {previous['source']}" if previous else None
                        if previous.get("quote"):
                            provenance += "\n\n" + previous["quote"]
                        value = st.text_input(labels.get(field, LABELS[field]),
                                              value=previous.get("value", ""), max_chars=500, help=provenance,
                                              key=f"book-{key}-{selected}-{source_type}-{field}").strip()
                        if value:
                            values[field] = (previous if value == previous.get("value") else
                                             dict(value=value, status="人工修订", source="研究者录入"))
            if st.button("确认并下一份", type="secondary"):
                shown_fields = {*primary_fields, *extra_fields}
                updated = {field: row for field, row in book["fields"].items() if field not in shown_fields}
                confirmed = dict(book, fields=updated | values, source_type=source_type,
                                 confirmed=True, auto_confirmed=False)
                sources = list(source_names)
                index = sources.index(source)
                next_source = sources[min(index + 1, len(sources) - 1)]
                transition(folder, state, state["phase"], books=state["books"] | {source: confirmed},
                           on_saved=partial(st.session_state.update,
                                            {f"bibliography-source-{folder.name}-next": next_source}))


def inline_parse_warnings(folder, state):
    labels = {row["source"]: row["label"] for row in state["sources"]}
    _, pending = intake_mod.extraction_readiness(state)
    for source, images in pending.items():
        if state["provider"] == "deepseek":
            st.caption(f"{labels[source]} 有 {len(images)} 张未转录图片，开始提取时默认跳过。需要纳入时请先手动转录并保存。")
            if state["phase"] == "blocked":
                visuals(folder, state, source, inline=True)
            continue
        ready = sum("draft" in image for image in images)
        count = len(images)
        detail = (f"{count} 张图片的转录草稿已生成，等待核对。" if ready == count else
                  f"{count} 张图片待处理，其中 {ready} 张已有转录草稿。")
        if empty := sum(image.get("draft") == "" for image in images):
            detail += f"其中 {empty} 张 AI 未识别出文字，已预选「该图无需录入」。"
        location = "下方" if state["phase"] == "blocked" else "「本批资料」中选中该文件后，在「图表转录」里"
        st.warning(f"{labels[source]} 的 {detail}请在{location}核对原图并点击「保存图片核对结果」。")
        if state["phase"] == "blocked":
            visuals(folder, state, source, inline=True)
    parse_confirmation(folder, state, labels)


def start_extraction(folder, state, **changes):
    transition(folder, state, "retrieve_queued", retrieve_run=uuid4().hex, frozen_books=state["books"],
               feedback=[], correct=[], progress=None, parse_issues=[], error=None, **changes)


def parse_confirmation(folder, state, labels):
    """List what was not parsed; only an explicit, recorded confirmation continues without it."""
    issues = state.get("parse_issues", [])
    for issue in issues:
        label = labels.get(issue["source"], issue["source"])
        if unparsed := issue.get("issues"):
            listed = "\n".join(f"- {ingest.describe_issue(text)}" for text in unparsed)
            st.warning(f"{label} 解析未完成，以下内容未解析：\n\n{listed}")
        else:
            st.warning(f"{label} 解析未完成。{issue['reason']}")
    if not issues or not all(ingest.confirmable(issue.get("issues")) for issue in issues):
        return
    key = f"parse-confirm-{folder.name}-{state['retrieve_run']}"
    agreed = st.checkbox("我已核对上述未解析内容，确认在缺少这些内容的情况下继续提取", key=key)
    if st.button("确认并继续提取", disabled=not agreed, key=key + "-run"):
        hashes = {row["source"]: row["hash"] for row in state["sources"]}
        confirmed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        adapters = dict(state["adapters"])
        for issue in issues:
            source = issue["source"]
            adapters[source] = dict(source_hash=hashes[source], images=adapters.get(source, {}).get("images", []),
                                    confirmation=dict(confirmed_issues=issue["issues"], confirmed_at=confirmed_at))
        start_extraction(folder, state, adapters=adapters)


def extraction_form(folder, state, *, intake=False):
    pending_books, pending_images = intake_mod.extraction_readiness(state)
    blocked = state["phase"] == "blocked"
    initialization_failed = blocked and state.get("retry") in {"bibliography_queued"}
    show_pause = blocked and not (initialization_failed or pending_images or state.get("parse_issues"))
    resumable = show_pause and state.get("retry") == "retrieve_queued" and state.get("retrieve_run")
    st.markdown("#### 信息提取")
    if show_pause:
        documents = (state.get("progress") or {}).get("documents", {}).values()
        done = sum(document.get("completed_batches", 0) for document in documents)
        total = sum(document.get("batches", 0) for document in documents)
        saved = f"已校验的 {done} / {total} 批已保存，" if total else "已完成的部分已保存，"
        notice_state = state
        if intake and state.get("error_type") == "ValueError":
            notice_state = dict(state, error="提取结果需要核对")
        resume = "点击「开始提取」从中断处继续"
        if recheck := {"ModelQuotaError": "额度", "ModelBalanceError": "余额"}.get(state.get("error_type")):
            resume = f"恢复后先重新查询{recheck}，再{resume}"
        blocked_notice(notice_state, "信息提取已暂停：", saved + resume + "，不会重做已校验的批次。")
        if not (resumable and not pending_books):
            blocked_details(state)
    inline_parse_warnings(folder, state)
    if initialization_failed:
        blocked_notice(state, "资料初始化遇到问题：", "点击「重试资料解析」重新识别。")
        resume_run(folder, state, label="重试资料解析")
        return
    if resumable and not pending_books:
        resume_run(folder, state, label="开始提取")
        retrieval_progress(state)
        return
    if blocked:
        blocked_login(folder, state, state["provider"], notice=show_pause)
        update_key_action(folder, state, state["provider"], "intake-update-key")
    if show_pause:
        retrieval_progress(state)
    # DeepSeek cannot read pictures: it skips the untranscribed ones at start instead of waiting for them.
    unreviewed = sum(map(len, pending_images.values())) if state["provider"] != "deepseek" else 0
    waiting = [f"{len(pending_books)} 份待确认"] if pending_books else []
    if unreviewed:
        waiting.append(f"{unreviewed} 张图片待核对")
    # The primary action stays pinned to the bottom of the viewport (see the sticky rule in the page CSS).
    with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center",
                      gap="small", key="intake-review-actions"):
        auto = {source: dict(book, auto_confirmed=False)
                for source, book in state["books"].items()
                if book.get("auto_confirmed") and intake_mod.bibliography_ready(book)}
        with st.container(horizontal=True, vertical_alignment="center", width="content", gap="small"):
            if st.button("全部确认", disabled=not auto, help="仅确认 AI 已自动确认的资料。"):
                transition(folder, state, state["phase"], books=state["books"] | auto)
            if not auto and (pending_books or not unreviewed):
                st.caption("待确认的资料需要逐份核对。" if pending_books else "资料信息已全部确认。")
        with st.container(horizontal=True, vertical_alignment="center", horizontal_alignment="right",
                          width="content", gap="small"):
            if waiting:
                st.caption("还有 " + "、".join(waiting), width="content")
            start = st.button("开始提取", type="primary", disabled=bool(waiting))
    if start:
        changes = {}
        if pending_images:
            adapters = dict(state["adapters"])
            for source, images in pending_images.items():
                existing = adapters.get(source, {}).get("images", [])
                pending_locations = {image["location"] for image in images}
                entries = [entry for entry in existing if entry["location"] not in pending_locations]
                entries.extend(dict(location=image["location"], media_hash=image["media_hash"],
                                    method="visual_transcription", status="no_research_text",
                                    review_note="用户开始提取，选择跳过未转录图片（DeepSeek 未识别）")
                               for image in images)
                digest = next(row["hash"] for row in state["sources"] if row["source"] == source)
                adapters[source] = dict(source_hash=digest, images=entries)
            changes["adapters"] = adapters
        start_extraction(folder, state, **changes)


def source_titles(state):
    """Bibliography title of each batch source, falling back to its uploaded file name."""
    return {row["source"]: state["books"].get(row["source"], {}).get("fields", {}).get("title", {}).get("value")
            or row["label"] for row in state["sources"]}


UNIT_MARK = "⚠ 单位待核"


def unit_mark(atom):
    return UNIT_MARK if common.unit_doubt(atom) else ""


def unit_doubt_notice(atoms, titles):
    """A list of evidence opens with every item whose unit its source does not print."""
    doubted = [atom for atom in atoms if common.unit_doubt(atom)]
    if not doubted:
        return
    st.warning(f"**{UNIT_MARK} {len(doubted)} 条**：以下数值的单位未在原文引句或锚点中出现，请对照原文核对。")
    st.dataframe([{"信息": atom["summary"], "数值": atom["value"], "单位": atom["unit"],
                   "原文引句": validate.display_quote(atom), "来源": titles.get(atom["source"], atom["source"])}
                  for atom in doubted], hide_index=True, width="stretch")


def unknown_unit_notice(atoms, titles):
    unknown = [atom for atom in atoms if atom.get("value") is not None
               and str(atom.get("unit") or "").strip().casefold() in ("", "unknown")]
    with st.expander(f"未识别单位 {len(unknown)} 条 / Units not identified: {len(unknown)}"):
        st.caption("这里也包括原文没有单位的指数、比率和计数；不影响入库。 "
                   "This also includes indices, ratios and counts with no unit in the source; it does not block intake.")
        if unknown:
            st.dataframe([{"信息 / Claim": atom["summary"], "数值 / Value": atom["value"],
                           "原文引句 / Source quote": validate.display_quote(atom),
                           "来源 / Source": titles.get(atom["source"], atom["source"])}
                          for atom in unknown], hide_index=True, width="stretch")


def pending_items(profiles, titles):
    """Withheld and unextracted items and open review notes; doubted units are listed by unit_doubt_notice."""
    rows = [{"来源": titles.get(profile["source"], profile["source"]), "事项": note["reason"]}
            for profile in profiles for note in profile["coverage"].get("unresolved", [])
            if "evidence_id" not in note]
    if rows:
        with st.expander(f"待核清单 {len(rows)} 条（未入库、未提取的数值与复查意见）"):
            st.dataframe(rows, hide_index=True, width="stretch")


def show_quote(row, chunks, label=None):
    st.caption(f"{label or row['source']} · {row['location']}")
    if web := row.get("web_source"):
        if web["capture_kind"] == "article_excerpt":
            st.caption("网页正文摘录 · 未覆盖全部页面内容")
        st.link_button("打开网页原文", web["url"])
    block = chunks.get(row["chunk_id"])
    if not block:
        st.text(row["quote"])
        return
    text, start = block["text"], row["quote_start"]
    end = start + len(row["quote"])
    markup = html.escape(text[:start]) + "<mark>" + html.escape(text[start:end]) + "</mark>"
    st.html('<p style="white-space:pre-wrap;overflow-wrap:anywhere">' +
            markup + html.escape(text[end:]) + '</p>')


def verified_publication_view(folder, run):
    cache = st.session_state.setdefault("_verified_publication_view", {})
    return references_mod.publication_view(folder, run, cache)


VERIFICATION_LABELS = {"unverified": "未核实", "partially_verified": "部分核实",
                       "verified": "已核实", "contradicted": "存在反证"}


def synthesis_setup_form(folder, state):
    previous = state.get("task") or {}
    languages = {"zh-CN": "中文", "en": "英文"}
    catalog = state.get("catalog_run")
    if catalog:
        _, _, atoms, _ = library_projects.read_selection(shared_root(), folder.name, catalog)
        calls, sections = context_mod.synthesis_call_estimate(atoms)
        st.markdown(f"{len(atoms)} 条已选信息 · 预计综合 {sections} 节、调用 AI {calls} 次",
                    help="实际分节、审查修订和重试会影响次数。")
    with st.form("synthesis-setup-" + folder.name, border=False):
        question = state["objective"]
        objective = st.text_area("综合目标与用途", value=previous.get("objective", question)).strip()
        language_column, method_column = st.columns(2)
        with language_column:
            language = st.selectbox("输出语言", list(languages), index=int(previous.get("language") == "en"),
                                    format_func=languages.get)
        with method_column:
            methods = st.multiselect("综合方法", list(METHODS), default=previous.get("methods", ["thematic"]),
                                     format_func=METHODS.get)
        if st.form_submit_button("开始综合", type="primary"):
            if not question:
                st.error("请填写研究问题与纳入范围。")
            elif not objective:
                st.error("请填写综合目标与用途。")
            elif not methods:
                st.error("请至少选择一种综合方法。")
            else:
                task = document.task_config(dict(objective=objective, language=language, methods=methods,
                    scope_confirmation=f"研究者确认研究问题「{question}」及所选冻结资料范围。"))
                transition(folder, state, "synthesis_queued", synth_run=uuid4().hex, task=task,
                           retrieve_run=catalog, feedback=[])


EVIDENCE_ID = re.compile(r"E[0-9a-f]{24}")
CITATION_GROUP = re.compile(r"(?:\[E[0-9a-f]{24}\])+")
AUDIT_STATUS = {"passed": "通过", "provisional": "暂定通过", "blocked": "未通过"}


def evidence_numbers(units):
    """Number cited evidence by first appearance so readers see 证据 1, 2… instead of hashes."""
    order = dict.fromkeys(eid for unit in units for eid in unit["evidence_ids"])
    return {eid: number for number, eid in enumerate(order, 1)}


def evidence_label(eid, numbers, by_id):
    if eid in numbers:
        return f"证据 {numbers[eid]}"
    if eid in by_id:
        return f"证据「{by_id[eid]['summary'][:20]}」"
    return "相关证据"


def readable_text(text, numbers, by_id):
    def group(match):
        ids = EVIDENCE_ID.findall(match[0])
        if all(eid in numbers for eid in ids):
            return "〔证据 " + "、".join(str(numbers[eid]) for eid in ids) + "〕"
        return "〔" + "、".join(evidence_label(eid, numbers, by_id) for eid in ids) + "〕"
    text = CITATION_GROUP.sub(group, text)
    return EVIDENCE_ID.sub(lambda match: evidence_label(match[0], numbers, by_id), text)


def readable_review(text, numbers, by_id, language, positions=None):
    if language.lower().startswith("zh"):
        text = document.review_notice(text, positions)
    return readable_text(text, numbers, by_id)


def literal_text(text):
    """Model and source text shown as written: its punctuation makes no image, link, formula or emphasis."""
    return document.escape_outside_addresses(document.md_literal(" ".join(text.split())), re.compile(r"([$~#])"))


def no_formulas(markdown):
    """Compiled Markdown already keeps model text literal except for the marks Streamlit reads as math or strikes."""
    return document.escape_outside_addresses(markdown, re.compile(r"(?<!\\)([$~])"))


def paragraph_label(pid):
    return f"第 {int(pid[1:])} 段"


def audit_summary(audit):
    synthesis = ("AI 复查与写作在同一上下文完成，非独立复查" if audit["synthesis_status"] == "provisional"
                 else "AI 复查在独立上下文完成")
    structure = "通过" if audit["structural_status"] == "passed" else "未通过"
    st.markdown(f"**验收结论：{AUDIT_STATUS[audit['status']]}**",
                help=f"程序结构校验{structure}；{synthesis}；语义判断由 AI 申报、未经程序验证。")


def source_notice(prefix=""):
    st.caption(prefix + "来源未独立核查")


def run_label(history, index):
    row = history[index]
    latest = "（最新）" if index == len(history) - 1 else ""
    return f"第 {index + 1} 次交付{latest} · {row['task']['objective'][:40]}"


@st.dialog("退回修订")
def return_draft(folder, state, paragraph):
    run = state["synth_run"]
    st.caption(paragraph_label(paragraph))
    with st.form("return-draft-" + run, border=False):
        note = st.text_area("修订意见")
        if st.form_submit_button("退回修订", type="primary"):
            if not note.strip():
                st.warning("请填写修订意见。")
            else:
                st.session_state["draft-return"] = (folder.name, state["revision"], paragraph, note.strip())
                st.rerun()


def new_synthesis(folder, state, current):
    with st.expander("调整综合设置"):
        synthesis_setup_form(folder, current)
    run = state["synth_run"]
    objective = st.text_area("沿用已选信息发起综合", value=state["task"]["objective"],
                             key="reuse-objective-" + run)
    if st.button("沿用设置开始综合",
                 disabled=state["phase"] not in {"published", "analysis_published"} or not objective.strip()):
        transition(folder, state, "synthesis_queued", synth_run=uuid4().hex, retrieve_run=state["retrieve_run"],
                   task=state["task"] | {"objective": objective.strip()}, feedback=[])


def draft_view(folder, state, *, current=None):
    published = current is not None
    run = state["synth_run"]
    final, work = common.run_paths(folder, run, "synthesize")
    retrieval = state["retrieve_run"]
    plan, audit, by_id, _ = verified_publication_view(folder, retrieval)
    view = projects_mod.read((final / "synthesis.json") if published else (work / "candidate.json"))
    language = state["task"]["language"]
    numbers = evidence_numbers(view["units"])
    if published:
        with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
            st.subheader("综合成果", width="content")
            with st.popover("发起新综合", disabled=state["phase"] not in {"evidence_review", "published",
                                                                       "analysis_published"}):
                new_synthesis(folder, state, current)
        source_notice()
        with st.container(horizontal=True, vertical_alignment="center", gap="xsmall"):
            audit_summary(view["audit"])
            with st.popover("下载"):
                report_downloads((final / "synthesis.html").read_bytes(), "synthesis",
                                 markdown=(final / "synthesis.md").read_bytes(), key="synthesis-" + run)
                transfer_download("workspace", "synthesis-data-" + run)
        show_service_changes(state.get("service_changes", []))
        text = (final / "synthesis.md").read_text(encoding="utf-8")
    else:
        st.subheader("复核综合稿")
        show_service_changes(state.get("service_changes", []))
        source_notice("候选稿 · ")
        text = (work / "candidate.md").read_text(encoding="utf-8")
        zh = language.lower().startswith("zh")
        request = common.load_record(work / "request.json")
        parsed = document.parse_document(text, zh=zh)
        positions = review_positions(folder / "checkpoints" / run / "large", parsed, request["task"])
        current = document.without_resolved_losses(view["limitations"], view["dispositions"])
        open_notes = [x for x in current if x.startswith(collaboration_mod.OPEN_PREFIX)]
        discarded = [x for x in current if x not in open_notes
                     and ("保留原稿：" in x or "已保留复核前原稿：" in x)]
        # Everything else published under 局限与说明: withheld sentences, omitted important facts.
        # Doubted units have their own notice below.
        unit_prefix = document.UNIT_PREFIX[zh]
        other = [x for x in current if x not in open_notes and x not in discarded and not x.startswith(unit_prefix)]
        # Publication adds its processing statements to these limitations; show them before delivery too.
        other += document.processing_notices(view, by_id, request["input"], zh)
        # Numbered as publication numbers them, so a marker in a paragraph finds its text in the preview.
        noted = {note["id"] for note in view["notes"] if without_internal(note["text"])}
        note_numbers = {nid: number for number, nid in enumerate(
            [nid for nid in NOTE.findall(parsed["text"]) if nid in noted], 1)}
        def listed(notes, prefix=""):
            return "\n".join("- " + literal_text(readable_review(
                note.removeprefix(prefix), numbers, by_id, language, positions)) for note in notes)
        pending = []
        if open_notes:
            pending.append(f"AI 复核仍有 {len(open_notes)} 条未决意见，请核对后修订相关段落或确认交付：\n\n"
                           + listed(open_notes, collaboration_mod.OPEN_PREFIX))
        if discarded:
            pending.append("**修订校验结果**\n\n" + listed(discarded))
        if other:
            pending.append("**局限与说明（随稿发布）**\n\n" + listed(other))
        if pending:
            st.warning("**待复核事项**\n\n" + "\n\n".join(pending))
        diagnostics = [note for note in open_notes if document.review_notice(note) != note] + discarded
        if diagnostics:
            with st.expander("复核技术细节"):
                st.code("\n".join(map(without_review_locations, diagnostics)), language=None)
    checklist = (final if published else work) / 'duplicate-notices.md'
    if checklist.is_file():
        content = checklist.read_bytes()
        with st.expander('疑似重复清单'):
            st.markdown("\n".join(line if re.fullmatch(r"# 疑似重复清单|## \d+|", line) else literal_text(line)
                                  for line in content.decode('utf-8').splitlines()))
            st.download_button('下载疑似重复清单', content, file_name='duplicate-notices.md',
                               mime='text/markdown', key='duplicate-notices-' + run)
    unit_doubt_notice(by_id.values(), dict(library_source_titles(folder.parents[1])))
    if not published:
        # The same call confirmation makes, so what is read here is what will be delivered.
        delivery = document.render_publication(view, parsed, by_id, request["task"], request["input"],
                                               review_positions=positions)[0]
        with st.expander("交付稿预览"):
            st.markdown(no_formulas(delivery))
    rows = view["paragraphs"]
    units = {unit["id"]: unit for unit in view["units"]}
    left, right = st.columns([2, 3])
    with left:
        st.markdown("**逻辑提纲**")
        if published:
            # The published Markdown carries no paragraph markers; its headings are the navigation.
            sections = []
            for line in text.splitlines():
                if line.startswith("#"):
                    sections.append([line.lstrip("# "), []])
                elif sections:
                    sections[-1][1].append(line)
            section = st.radio("逻辑提纲", range(len(sections)),
                               format_func=lambda index: literal_text(
                                   re.sub(r"\\([\\`*_\[\]<>|])", r"\1", sections[index][0])),
                               label_visibility="collapsed", key="section-" + run)
            safe_text = "\n".join(sections[section][1])
        else:
            labels = {}
            title = ""
            for line in text.splitlines():
                if line.startswith("#"):
                    title = literal_text(line.lstrip("# "))
                elif marker := re.fullmatch(r"<!-- (P[0-9]{3,}) -->", line):
                    pid = marker[1]
                    labels[pid] = f"{paragraph_label(pid)} · {title}" if title else paragraph_label(pid)
            paragraph = st.radio("逻辑提纲", [row["id"] for row in rows], format_func=labels.__getitem__,
                                 label_visibility="collapsed", key="para-" + run)
            safe_text = re.sub(r"<!--.*?-->", "", text)
            if paragraph and (match := re.search(
                    r"<!--\s*" + re.escape(paragraph) + r"\s*-->\s*(.*?)(?=\n\s*(?:<!-- P|#)|\Z)", text, flags=re.S)):
                safe_text = match[1]
            safe_text = NOTE.sub(lambda note: "" if note[1] not in note_numbers else
                                 f"〔注{note_numbers[note[1]]}〕" if zh else f"[n{note_numbers[note[1]]}]", safe_text)
    with right:
        if published:
            with st.container(horizontal=True, vertical_alignment="bottom", gap="small"):
                paragraph = st.selectbox("查看引用", [row["id"] for row in rows], format_func=paragraph_label,
                                         key="para-" + run, width=260)
                paragraph_evidence(rows, units, paragraph, numbers, by_id, state, run)
        st.markdown(no_formulas(readable_text(safe_text, numbers, by_id)))
        if not published:
            paragraph_evidence(rows, units, paragraph, numbers, by_id, state, run)

    if not published:
        revision = st.session_state.pop("draft-return", None)
        if revision and revision[:2] == (folder.name, state["revision"]):
            _, _, paragraph_id, note = revision
            transition(folder, state, "synthesis_queued", synth_run=uuid4().hex,
                       feedback=state["feedback"] + [{"paragraph": paragraph_id, "note": note, "source_run": run}])
        with st.container(horizontal=True, horizontal_alignment="right", gap="small"):
            if st.button("退回修订…"):
                return_draft(folder, state, paragraph)
            if st.button("确认交付", type="primary"):
                transition(folder, state, "publish_queued")
    with st.popover("本次相关信息"):
        st.text(plan["selection"]["objective"])
        counts = audit["selection"]
        st.caption(f"逐项审查 {counts['reviewed']} 条，选入 {counts['included']} 条。")
        report_downloads((folder / "output" / retrieval / "report.html").read_bytes(),
                         "selection", key="synthesis-selection-" + run)


def paragraph_evidence(rows, units, paragraph, numbers, by_id, state, run):
    if not paragraph:
        return
    record = next(row for row in rows if row["id"] == paragraph)
    ids = list(dict.fromkeys(eid for uid in record["unit_ids"] for eid in units[uid]["evidence_ids"]))
    if ids:
        with st.popover(f"查看本段引用的相关信息（{len(ids)} 条）", type="tertiary"):
            eid = st.selectbox("引用与原文", ids, key="ref-" + run,
                               format_func=lambda eid: f"证据 {numbers[eid]} · {by_id[eid]['summary']}")
            labels = {row["source"]: row["label"] for row in state["sources"]}
            show_quote(by_id[eid], {}, labels.get(by_id[eid]["source"], by_id[eid].get("report_label")))


@st.dialog("连接 DeepSeek")
def project_key_dialog(folder):
    with st.form("connect-deepseek-" + folder.name, border=False):
        key = st.text_input("项目 DeepSeek API Key", type="password", max_chars=256).strip()
        submit = st.form_submit_button("保存密钥", type="primary")
    if submit:
        if not valid_key(key):
            st.error("请输入有效的 DeepSeek API Key。")
            return
        try:
            save_deepseek_key(key, folder)
        except (ValueError, OSError, Timeout) as exc:
            st.error(str(exc))
            return
        st.rerun()


def blocked_notice(state, summary, action):
    """State what was kept and what to click, once; the actions follow directly beneath it."""
    reason = state.get("error") or ""
    st.warning(f"{summary}{reason.rstrip('。')}。{action}" if reason else f"{summary}{action}")


def blocked_details(state):
    """The raw cause, folded for diagnosis, after the actions."""
    if state.get("error_detail"):
        with st.expander("技术细节"):
            st.code(state["error_detail"], language=None, wrap_lines=True)


def deepseek_preflight(key):
    with st.spinner("正在查询 DeepSeek 余额……"):
        available = host.balance_available(key)
    if available is False:
        st.warning("DeepSeek 余额不足。请充值后再试，或切换 AI 服务。")
        return False
    if available is None:
        st.caption("当前无法确认 DeepSeek 余额。")
    return True


def service_summary(provider, model, effort):
    return f"{AI_LABELS[provider]} · {model} · 推理强度 {effort_label(effort)}"


def service_caption(state, *, status):
    """The project's connection row; shown only while the connection needs the researcher."""
    settings = state["ai_settings"]
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        st.badge(status, color="orange")
        st.markdown(service_summary(state["provider"], settings["model_name"], settings["reasoning_effort"]))


@st.dialog("未选入的信息及排除理由", width="large")
def excluded_information(root, plan, titles):
    candidates = library_projects.reviewed_candidates(root, plan)
    decisions = plan["decisions"]
    rows = [{"信息": atom["summary"], "排除理由": decisions[eid]["reason"],
             "来源": titles.get(atom["source"], atom["source"])}
            for eid, atom in candidates.items() if decisions[eid]["role"] == "exclude"]
    if rows:
        st.dataframe(rows, hide_index=True, width="stretch")
    else:
        st.write("没有未选入的信息。")


def show_service_changes(changes):
    for change in changes:
        before, after = (change[key] for key in ("previous", "current"))
        st.caption("已切换 AI · " + " → ".join(
            f"{AI_LABELS[item['provider']]} / {item['ai_settings']['model_name']} / "
            f"{effort_label(item['ai_settings']['reasoning_effort'])}" for item in (before, after)))


def resume_label(retry):
    """Every resume button is 「继续」 plus what it continues."""
    return ("继续情报分析" if retry.startswith("analysis_") else
            "继续查找相关信息" if retry == library_projects.SELECTION_JOB else "继续信息综合")


def blocked_login(folder, state, provider, *, notice=True):
    """The subscription login entry of a paused run, directly under its pause notice.

    The notice already says the login is needed; the warning is repeated only when it does not
    (no notice shown, or the researcher picked this service in place of the run's). A call the service
    rejected offers the entry even though the CLI still reports a login."""
    if provider not in projects_mod.SUBSCRIPTIONS:
        return
    if error := subscription_login_error(provider):
        if not notice or provider != state["provider"]:
            st.warning(error)
    elif provider != state["provider"] or state.get("error_type") != "ModelAuthError":
        return
    subscription_login_actions(provider, "retry-" + folder.name)


def update_key_action(folder, state, provider, key):
    """Only a rejected credential is fixed by a new key; network and quota failures are not."""
    if provider == state["provider"] == "deepseek" and state.get("error_type") == "ModelAuthError"             and st.button("更新 DeepSeek API Key", key=key):
        project_key_dialog(folder)


def recheck_gate(scope, provider, *, balance_block, quota_block):
    """(disabled, hint) of the primary button of a balance or quota pause, from the re-checks stored under `scope`.

    The pause notice already names the cause, so the grey hint is only for what the notice cannot know."""
    balance = st.session_state.get(scope + "-balance")
    quota_marker = scope + "-quota"
    if provider == "deepseek" and (balance is False or (balance_block and balance is not True)):
        return True, "DeepSeek 余额不足。" if balance is False and not balance_block else ""
    if quota_block and st.session_state.get(quota_marker) is not True:
        if quota_marker not in st.session_state:
            return True, ""
        name = SUBSCRIPTION_NAMES[provider][0]
        return True, (f"暂时无法确认 {name} 额度已恢复。" if st.session_state[quota_marker] is None
                      else f"重新查询后，{name} 额度仍未恢复。")
    return False, ""


def recheck_actions(scope, provider, key, *, balance_block, quota_block):
    """The re-check buttons of a balance or quota pause; each stores its result under `scope` and reruns."""
    balance = st.session_state.get(scope + "-balance")
    if provider == "deepseek" and key and (balance_block or balance is False) and st.button(
            "重新查询 DeepSeek 余额", key=scope + "-check"):
        with st.spinner("正在查询 DeepSeek 余额……"):
            st.session_state[scope + "-balance"] = host.balance_available(key)
        st.rerun()
    if quota_block and st.button(f"重新查询 {SUBSCRIPTION_NAMES[provider][0]} 额度", key=scope + "-quota-check"):
        with st.spinner(f"正在查询 {SUBSCRIPTION_NAMES[provider][3]} 共用额度……"):
            st.session_state[scope + "-quota"] = projects_mod.AI_PROVIDERS[provider].quota_available()
        st.rerun()


def resume_run(folder, state, *, label=None, back=None):
    """The paused page's actions: login or key entry, the primary resume button, a re-check that only
    balance or quota pauses get, one text link back (`back` = (label, action)) and the AI switch panel."""
    label = label or resume_label(state["retry"])
    retry = state["retry"]
    scope = f"resume-{folder.name}-{state['revision']}"
    login_slot, key_slot = st.container(), st.container()
    action_row = st.container(horizontal=True, vertical_alignment="center", gap="small")
    back_slot, panel_slot = st.container(), st.container()
    provider = state["provider"]
    settings = state["ai_settings"]
    if retry in AI_RUNNING:
        with panel_slot, ai_settings_panel(scope, key="resume-ai-settings", current=(provider, settings),
                                           attention=False, connection=False) as (provider, settings):
            pass
    with login_slot:
        blocked_login(folder, state, provider)
    with key_slot:
        update_key_action(folder, state, provider, scope + "-update-key")
    key = credential(provider, folder)
    balance_block = provider == state["provider"] == "deepseek" and (
        state.get("error_type") == "ModelBalanceError" or "余额不足" in (state.get("error") or ""))
    marker = scope + "-balance"
    quota_block = provider == state["provider"] and provider in projects_mod.SUBSCRIPTIONS and (
        state.get("error_type") == "ModelQuotaError" or "订阅额度已用完" in (state.get("error") or ""))
    need_key = retry in AI_RUNNING and provider == "deepseek" and not key
    # The pause notice above already gives the cause; only what the notice cannot know is added here.
    if need_key:
        disabled, hint = True, "请先配置 DeepSeek API Key。"
    else:
        disabled, hint = recheck_gate(scope, provider, balance_block=balance_block, quota_block=quota_block)
    with action_row:
        if st.button(label, key=scope, type="primary", disabled=disabled):
            if provider == "deepseek" and retry in AI_RUNNING and not deepseek_preflight(key):
                st.session_state[marker] = False
                st.rerun()
            changes = projects_mod.resume_settings(state, provider, settings)
            transition(folder, state, retry, resume_key=key, **changes)
        # Re-checks follow the primary button.
        recheck_actions(scope, provider, key, balance_block=balance_block, quota_block=quota_block)
        if need_key and st.button("配置 DeepSeek API Key", key=scope + "-key"):
            project_key_dialog(folder)
    with back_slot:
        if hint:
            st.caption(hint)
        if back and st.button(back[0], key=scope + "-back", type="tertiary"):
            back[1]()
        if "model_calls" in state:
            st.caption(f"本次运行累计 {state['model_calls']} 次 AI 调用 · "
                       f"本次已复用 {state.get('reused_steps', 0)} 个已保存步骤")
    blocked_details(state)


def project_job_status(folder, state):
    phase = state["phase"]
    provider = project_provider(state)
    key = credential(provider, folder)
    if phase in AI_RUNNING and provider == "deepseek" and not key:
        if not state.get("shared_library") and st.button("输入 DeepSeek API Key"):
            project_key_dialog(folder)
    elif phase in RUNNING:
        live_status(folder, key, shared=bool(state.get("shared_library")))
    elif phase == "blocked":
        retry = state.get("retry") or ""
        if state.get("error_type") == "CheckpointCorrupt":
            revision = "".join(f"「{literal_text(row['note'])}」" for row in state.get("feedback") or [])
            blocked_notice(state, "无法继续本次综合：",
                           "继续运行不会修复，也不会自动重建。请点击「返回已选信息」后重新开始综合；原件与已选信息不受影响，"
                           "但会重新调用 AI"
                           + (f"，本次的修订意见{revision}和尚未交付的上一版稿件不会带过去，请先记下。" if revision else "。"))
        elif retry in {"synthesis_queued", "publish_queued", library_projects.SELECTION_JOB} or retry.startswith("analysis_"):
            blocked_notice(state, "已暂停：", f"已完成的步骤已保存。恢复服务后可点击「{resume_label(retry)}」。")


def labeled_text(label, value):
    st.html(f'<p class="project-field"><strong>{html.escape(label)}</strong>{html.escape(value)}</p>')


def analysis_result(candidate):
    confidence = {"high": "高", "moderate": "中", "low": "低", "unknown": "未知"}
    for judgment in candidate["judgments"]:
        with st.container(gap="xxsmall"):
            st.html(f'<p class="project-field"><strong>{html.escape(judgment["statement"])}</strong></p>')
            labeled_text("置信度", confidence[judgment["confidence"]] + " · " + judgment["confidence_basis"])
            labeled_text("理由", judgment["rationale"])
    if st.button("查看分析方法、假设、证据缺口及审查", icon=":material/fact_check:"):
        analysis_details(candidate)


@st.dialog("分析方法、假设、证据缺口及审查", width="large")
def analysis_details(candidate):
    st.markdown("#### 分析方法")
    for method in candidate["methods"]:
        with st.container(gap="xxsmall"):
            labeled_text("方法", method["name"])
            labeled_text("依据", method["rationale"])
            artifact = method["artifact"]
            if artifact["format"] == "table":
                st.dataframe(dict(zip(artifact["columns"], zip(*artifact["rows"], strict=True), strict=True)),
                             hide_index=True)
            else:
                labeled_text("分析记录", artifact["text"])
            for limitation in method["limitations"]:
                labeled_text("限制", limitation)
    st.markdown("#### 假设")
    if not candidate["hypotheses"] and not any(row["assumptions"] for row in candidate["judgments"]):
        st.caption("无记录。")
    for hypothesis in candidate["hypotheses"]:
        labeled_text("假设", hypothesis["statement"])
        labeled_text("评估", hypothesis["assessment"])
    for index, judgment in enumerate(candidate["judgments"], 1):
        for assumption in judgment["assumptions"]:
            labeled_text(f"判断 {index} 的前提", assumption)
    st.markdown("#### 证据缺口")
    if not candidate["gaps"]:
        st.caption("无记录。")
    priorities = {"high": "高", "medium": "中", "low": "低"}
    statuses = {"open": "待补充", "resolved": "已解决", "unavailable": "无法补充"}
    for gap in candidate["gaps"]:
        labeled_text("涉及问题", gap["question"])
        labeled_text("缺少证据", gap["missing"])
        labeled_text("补充方式", gap["supplement"])
        st.caption(f"优先级 {priorities[gap['priority']]} · {statuses[gap['status']]}")
    st.markdown("#### 审查结论")
    review = candidate["review"]
    st.caption("独立上下文复查" if review["method"] == "independent_context" else "同一上下文复查")
    labeled_text("审查来源", review["origin"])
    for key, label in (("findings", "审查发现"), ("corrections", "修正"), ("unresolved", "未解决")):
        for item in review[key]:
            labeled_text(label, item)
    for limitation in candidate["limitations"]:
        labeled_text("研究局限", limitation)


@st.dialog("更换研究问题并重新选取相关信息")
def reselect_question(folder, state):
    st.caption("将放弃当前研究契约，回到相关信息重新选取。")
    if st.button("确认更换", type="primary", key="project-reselect-confirm"):
        transition(folder, state, "evidence_review")


def analysis_page(folder, state):
    phase = state["phase"]
    run = state.get("analysis_run")
    if phase.startswith("analysis_") or (phase == "blocked" and state.get("retry", "").startswith("analysis_")):
        project_job_status(folder, state)
        if phase == "blocked":
            retry = state.get("retry")
            # Leaving is offered only while no research contract is confirmed (explore) or for a supplement.
            back = (("返回补充前的研究状态", partial(transition, folder, state, state["analysis_return_phase"], error=None))
                    if retry in {"analysis_search_queued", "analysis_web_queued"} else
                    ("返回已选信息", partial(transition, folder, state, "evidence_review", error=None))
                    if retry == "analysis_explore_queued" else None)
            resume_run(folder, state, label="继续情报分析", back=back)
            return
        if phase in jobs_mod.JOBS:
            return
    if phase == "analysis_review":
        try:
            request, research, evidence = analyze.context(folder, run)
        except (OSError, ValueError, KeyError) as exc:
            st.error(str(exc))
            return
        left, right = st.columns([2, 3])
        with left.container(gap="xsmall"):
            st.subheader("研究契约")
            st.caption("双方确认的核心问题、范围、目的、判断标准与限制；确认后才执行分析。")
            if research["proposal"]:
                for key, label in (("question","核心问题"),("scope","范围"),("purpose","目的"),("criteria","判断标准"),("constraints","限制")):
                    labeled_text(label, research["proposal"][key])
            for gap in research["gaps"]:
                labeled_text("信息缺口", gap)
        with right:
            st.subheader("研究对话")
            for direction in research["directions"]:
                with st.popover(direction["question"], type="tertiary"):
                    for key in ("value","hypothesis","method","gap","limitation"):
                        st.text(direction[key])
                    for eid in direction["evidence_ids"]:
                        e = evidence[eid]
                        st.text(f"{eid} | {e['source']} | {e['location']}\n{e['quote']}")
            st.text(research["recommendation"])
            for decision in research["decisions"]:
                with st.chat_message("assistant"):
                    st.text(decision["question"])
                with st.chat_message("user"):
                    st.text(decision["answer"])
            question = research["next_question"]
            if question:
                st.text(question["question"])
                st.text("建议：" + question["recommendation"])
            with st.form("analysis-dialogue-" + run + str(research["revision"]), border=False):
                reply = st.text_area("研究意见或回答")
                if st.form_submit_button("继续聚焦"):
                    if reply.strip():
                        transition(folder, state, "analysis_focus_queued",
                                   analysis_revision=research["revision"], analysis_reply=reply.strip())
                    else:
                        st.warning("请填写研究意见。")
            with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                if research["proposal"] and not question and st.button("确认研究契约并执行分析", type="primary"):
                    transition(folder, state, "analysis_execute_queued", analysis_revision=research["revision"])
                if state.get("catalog_run"):
                    with st.popover("⋯", help="更多操作"):
                        if st.button("更换研究问题并重新选取相关信息", type="tertiary", key="project-reselect"):
                            reselect_question(folder, state)
        return
    history = state.get("analysis_history", [])
    if history:
        source_notice()
        selected = st.selectbox("已交付情报分析", range(len(history)), index=len(history)-1,
                                format_func=lambda index: f"第 {index + 1} 次分析 · {history[index]['objective']}")
        run = history[selected]["run"]
        try:
            checked = analyze.verify(folder, run)
            final, _ = analyze.paths(folder, run)
            body = common.unseal(projects_mod.read(final/"analysis.json"))
        except (OSError, ValueError, KeyError) as exc:
            st.error(str(exc))
        else:
            st.markdown(f"**验收结论：{AUDIT_STATUS[checked['status']]}**")
            analysis_result(body["candidate"])
            with st.popover("下载"):
                report_downloads((final / "analysis.html").read_bytes(), "analysis",
                                 markdown=(final / "analysis.md").read_bytes(), key="analysis-" + run)
                transfer_download("workspace", "analysis-data-" + run)
    if phase not in {"published","analysis_published","evidence_review"}:
        st.info("请先完成检索或综合。")
        return
    choices = list(state["history"])
    current = state.get("catalog_run")
    if current and (folder/"output"/current/"audit.json").exists():
        if not any(row["retrieve_run"] == current for row in choices):
            choices.append(dict(retrieve_run=current,synth_run=None))
    if not choices:
        st.info("请先完成并交付检索成果。")
        return
    source = choices[-1]
    retrieval, synthesis = source["retrieve_run"], source["synth_run"]
    if history:
        st.divider()
    st.subheader("开始新的分析")
    st.caption("情报分析：先由 AI 在已选信息中发现可研究的分析方向，经你确认研究契约后再执行分析。")
    with st.form("new-analysis", border=False):
        objective = st.text_area("研究主题或具体研究问题", value=state["objective"])
        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
            submitted = st.form_submit_button("发现分析方向", type="primary")
            st.caption("将使用上述已选信息范围发起分析。")
        if submitted:
            if not objective.strip():
                st.warning("请填写研究主题。")
            else:
                task = dict(objective=objective.strip(), language="zh-CN",
                            scope_confirmation="研究者明确确认使用冻结检索范围 "+retrieval)
                transition(folder, state, "analysis_explore_queued", analysis_run=uuid4().hex,
                           analysis_request=dict(retrieve_run=retrieval, synthesis_run=synthesis,
                                                 task=task),
                           analysis_revision=0, analysis_reply=None)


def config_value(name):
    if name in os.environ:
        return os.environ[name]
    try:
        return str(st.secrets.get(name, ""))
    except (FileNotFoundError, KeyError):
        return ""


def shared_online():
    return not chatgpt.local_mode()


def library_label():
    return "临时资料库" if shared_online() else "共享资料库"


@st.cache_resource
def open_local_library(data_root):
    return library_host.open_library(data_root)


def temporary_workspace():
    if "temporary-workspace" not in st.session_state:
        st.session_state["temporary-workspace"] = library_host.TemporaryWorkspace()
    return st.session_state["temporary-workspace"]


def shared_root():
    if shared_online():
        return temporary_workspace().root
    return open_local_library(str(projects_mod.data_root()))


def clean_committed_intakes(root):
    cleaned = library_ingest.finish_committed_batches(root)
    current = st.session_state.get("route", "").removeprefix("intake/")
    if current in cleaned:
        st.session_state.update(route="shared-library", completed_intake=current, **{"library-view": "信息检索"})


def finish_local_save():
    try:
        clean_committed_intakes(shared_root())
    except (OSError, Timeout, ValueError) as exc:
        st.error(f"资料库已保存，但本地暂存清理未完成；请重试。原因：{type(exc).__name__}")
        if st.button("重试", type="primary"):
            st.rerun()
        return False
    return True


def save_and_rerun(page=None):
    if page:
        st.session_state["route"] = page
    if finish_local_save():
        st.rerun()


def library_change(action, *args):
    try:
        action(*args)
    except (ValueError, OSError, Timeout) as exc:
        st.error(str(exc))
    else:
        st.session_state["notice"] = "已保存。"
        save_and_rerun()


def shared_intake_page():
    root = shared_root()
    clean_committed_intakes(root)
    batches = [p.parent for p in sorted((root / ".intake").glob("*/state.json"))
               if projects_mod.UUID.fullmatch(p.parent.name)]
    if len(batches) == 1:
        # Only one batch can be open at a time; skip the chooser and resume it directly.
        st.session_state["route"] = "intake/" + batches[0].name
        st.rerun()
    if batches:
        intake_header("继续处理资料", 2)
        st.info("请先选择要继续处理的批次。")
        for folder in batches:
            state = projects_mod.read_project(folder)
            with st.container(border=True):
                st.write("、".join(row["label"] for row in state["sources"]))
                st.caption(PHASES.get(state["phase"], "等待处理"))
                st.button("继续处理资料", key="resume-" + folder.name,
                          on_click=st.session_state.update, kwargs={"route": "intake/" + folder.name})
        return
    new_intake()


def report_downloads(page, name, *, markdown=None, key):
    def read_page():
        return page() if callable(page) else page

    if markdown is None:
        markdown = lambda: report.report_markdown(read_page())
    st.download_button("下载 Markdown", markdown, name + ".md", mime="text/markdown",
                       type="tertiary", key=key + "-md", on_click="ignore")
    st.download_button("下载 PDF", lambda: report.report_pdf(read_page()), name + ".pdf", mime="application/pdf",
                       type="tertiary", key=key + "-pdf", on_click="ignore")


def transfer_download(scope, key, *, label=None):
    root = shared_root()
    with closing(storage.open_library(root / "research.db")) as db:
        has_sources = db.execute("SELECT 1 FROM sources LIMIT 1").fetchone() is not None
        states = [json.loads(row[0]) for row in db.execute("SELECT payload FROM project_states")] if scope == "workspace" else []
    stable = all(state["phase"] in library_transfer.STABLE_PHASES for state in states)
    available = (has_sources or bool(states)) and stable
    workspace = temporary_workspace() if shared_online() else None

    def download():
        if workspace is None:
            return library_transfer.export_package(root, scope)
        with workspace.use() as active_root:
            return library_transfer.export_package(active_root, scope)

    st.download_button(label or ("下载资料 ZIP" if scope == "library" else "下载研究数据 ZIP"),
                       download if available else b"", "jinxuan-" + scope + ".zip",
                       mime="application/zip", type="tertiary", key=key, disabled=not available,
                       on_click="ignore", help="仅导出已确认资料与已验收成果，不包含原件、密钥或草稿。")
    if not stable:
        st.caption("完整工作区须等待研究任务完成；可先导出已确认资料。")


def import_counts(counts):
    labels = (("new_sources", "新增资料"), ("duplicate_sources", "重复资料"),
              ("new_versions", "新增信息版本"), ("duplicate_versions", "重复信息版本"),
              ("new_active", "待增量评估"), ("new_projects", "新增项目"),
              ("duplicate_projects", "重复项目"), ("new_objects", "新增成果文件"),
              ("skipped_dependencies", "跳过的关联记录"))
    st.write(" · ".join(f"{label} {counts[key]:,}" for key, label in labels))


def clear_transfer_preview():
    st.session_state.pop("transfer-preview", None)


@st.dialog("导入研究数据", on_dismiss=clear_transfer_preview)
def import_research_data():
    if shared_online():
        return
    root = shared_root()
    with st.container(key="transfer-upload-box"):
        uploaded = st.file_uploader("选择金轩研究数据包", type=["zip"], key="transfer-upload")
        localize_uploader("transfer-upload-box", library_transfer.MAX_BYTES)
    if uploaded is None:
        st.session_state.pop("transfer-preview", None)
        return
    data = uploaded.getvalue()
    identity = common.digest(data)
    preview = st.session_state.get("transfer-preview")
    if not preview or preview["identity"] != identity:
        st.session_state.pop("transfer-preview", None)
        preview = None
    if st.button("重新预检" if preview else "校验并预检", key="transfer-check"):
        st.session_state.pop("transfer-preview", None)
        try:
            with st.spinner("校验数据包、冻结引用与本地冲突……"):
                plan = library_transfer.plan_import(root, library_transfer.read_package(data))
            preview = {"identity": identity, "plan": plan}
            st.session_state["transfer-preview"] = preview
        except (ValueError, OSError, sqlite3.Error) as exc:
            st.error(str(exc))
            return
    if preview is None:
        return
    plan = preview["plan"]
    import_counts(plan.counts)
    if plan.conflicts:
        st.error("发现冲突，未写入任何研究数据。")
        for conflict in plan.conflicts:
            st.text(conflict)
        return
    if plan.active and "decisions" not in preview:
        st.caption("仅评估新增有效信息；完全重复的信息不会调用 AI。")
        saved_key = shared_deepseek_key()
        with ai_settings_panel("transfer", key="transfer-ai-settings", has_deepseek_key=bool(saved_key),
                               attention=False, connection=False) as (provider, settings):
            key = saved_key
            if provider == "deepseek" and not key:
                key = st.text_input("本次导入使用的 DeepSeek API Key（如需）", type="password",
                                    key="transfer-api-key")
        if st.button("评估新增信息", key="transfer-assess"):
            call = None

            def generate(prompt, payload):
                nonlocal call
                if call is None:
                    call = jobs_mod.job_generator({"provider": provider, "ai_settings": settings}, key, compact=False)
                return call(prompt, payload)

            generate.execution_identity = [provider, settings]
            try:
                with st.spinner("评估新增信息……"):
                    preview["decisions"], _ = library_transfer.assess_import(root, plan, generate)
            except (ValueError, OSError, sqlite3.Error, Timeout) as exc:
                st.error(str(exc).replace(key, "[密钥已隐藏]") if key else str(exc))
                return
        if "decisions" not in preview:
            return
    decisions = preview.get("decisions", {})
    if decisions:
        relations = {}
        for row in decisions.values():
            relation = row["relation"]
            relations[relation] = relations.get(relation, 0) + 1
        st.write(" · ".join(f"{LIBRARY_RELATIONS[relation]} {count:,} 条" for relation, count in relations.items()))
        if "pending" in relations:
            st.caption(PENDING_NOTE)
    confirmed = st.checkbox("确认仅追加数据，不覆盖本地已有记录", key="transfer-confirm-" + identity)
    if st.button("确认导入", type="primary", disabled=not confirmed, key="transfer-commit"):
        try:
            result = library_transfer.import_package(root, plan, decisions)
        except (ValueError, OSError, sqlite3.Error) as exc:
            st.error(str(exc))
        else:
            st.session_state.pop("transfer-preview", None)
            st.session_state["transfer-result"] = result
            st.rerun()


@st.dialog("确认放弃资料？")
def confirm_discard_batch(folder, *, partial=False, failed_only=False):
    st.warning("已入库的资料会保留，失败文件及其中间结果将永久删除。" if failed_only else
               "已入库的资料会保留，本批剩余文件及其中间结果将永久删除。" if partial
               else "本批上传文件和中间结果将永久删除。")
    cancel, confirm = st.columns(2)
    if cancel.button("取消"):
        st.rerun()
    if confirm.button("确认放弃失败文件" if failed_only else "确认放弃本批"):
        try:
            library_ingest.discard_batch(shared_root(), folder, failed_only=failed_only)
        except Timeout:
            st.warning("本批仍在处理，请稍后重试。")
        except (ValueError, OSError) as exc:
            st.error(str(exc))
        else:
            st.session_state["route"] = "shared-library"
            st.rerun()


def start_publication(folder, state, sources, closing=False):
    key = credential(state["provider"], folder)
    if state["provider"] == "deepseek" and not key:
        project_key_dialog(folder)
        return
    retain = temporary_workspace().retain if shared_online() else None
    library_publish.start(shared_root(), folder, state, key, sources, background_worker(), retain, closing)
    st.rerun()


def publication_feedback(folder, state, sources, job, clicked):
    """Shared by both confirm-intake entrances: one background job per batch and source snapshot."""
    kind, record = job["kind"], job["record"]
    if clicked and kind != "running":
        start_publication(folder, state, sources, closing=kind == "close_failed")
    if kind == "running":
        publication_progress(folder, sources)
    elif library_publish.needs_closing(state, sources, job):
        # The library already holds every source; the earlier request ended before the batch was closed.
        start_publication(folder, state, sources, closing=True)
    elif kind == "close_failed":
        st.warning("资料已全部保存到资料库，但本批收尾未完成。可再次点击确认入库重试收尾，不会重复写入。")
    elif kind == "partial":
        total = len(library_publish.selection(state, sources))
        st.warning(f"已保存 {len(job['committed'])} 份资料，其余 {total - len(job['committed'])} 份尚未入库。可再次确认入库。")
    if record and record["status"] == "failed" and kind in {"failed", "partial", "close_failed"}:
        st.error("这次未能确认入库，请稍后重试。")
        with st.expander("入库技术细节"):
            st.code(record["error"], language=None)


@st.fragment(run_every=3)
def publication_progress(folder, sources):
    state = active_project(folder)
    active = background_worker().progress(folder) is not None
    job = library_publish.status(shared_root(), folder, state, sources, active)
    if job["kind"] != "running":
        st.rerun()
    record = job["record"]
    if job["interrupted"]:
        # An app restart or a competing writer left the job unfinished; the saved checkpoints resume it.
        key = credential(state["provider"], folder)
        if not library_publish.can_resume(state, key):
            st.warning("上次入库被中断（应用重启或页面已关闭），且缺少 DeepSeek API Key，无法继续。"
                       "已完成的判断已保存，补充密钥后点击「重试入库」从中断处继续。")
            with st.container(horizontal=True, gap="small"):
                if st.button("输入 DeepSeek API Key"):
                    project_key_dialog(folder)
                if st.button("重试入库"):
                    start_publication(folder, state, record["sources"], closing=record.get("closing", False))
            return
        else:
            retain = temporary_workspace().retain if shared_online() else None
            library_publish.start(shared_root(), folder, state, key, record["sources"], background_worker(), retain,
                                  record.get("closing", False))
    st.info(f"正在入库{library_label()}：" + library_publish.stage_text(record))
    if record:
        if record["total"]:
            st.progress(min(record["done"] / record["total"], 1.0),
                        text=f"已判断 {record['done']} / {record['total']} 条信息 · 已发出 {record['requests']} 次 AI 请求")
        minutes, seconds = divmod(int(time() - record["started"]), 60)
        st.caption(f"已运行 {minutes} 分 {seconds:02} 秒 · 关闭或刷新页面不会中断，完成后状态自动更新")


def paused_intake_review(folder, state, committed):
    labels = {row["source"]: row["label"] for row in state["sources"]}
    issues = state.get("extraction_issues") or {}
    diagnostic = state.get("error_detail") or state.get("error") or ""
    st.warning("有资料未通过验收，其余已验收的资料可以先入库。未通过的资料会保留。")
    try:
        plan, profiles, atoms, _ = library_ingest.pending_publication(folder, state)
        if not issues:
            # Earlier runs stored failed block IDs only inside the diagnostic.
            documents = (state.get("progress") or {}).get("documents", {})
            ids = set(re.findall(r'"(CH[a-f0-9]{24})"\s*:', diagnostic))
            for job in plan["jobs"]:
                source = job["source"]
                if documents.get(source, {}).get("failed_batches"):
                    doc = retrieve.read_parse(folder / "library", job)
                    issues[source] = [dict(page=chunk.get("page"), row=validate.row_location(chunk), text=chunk["text"])
                                      for chunk in doc["chunks"]
                                      if chunk["chunk_id"] in ids]
    except (ValueError, OSError):
        st.warning("暂时无法读取已验收的资料。请查看技术细节，保留原件和当前批次。")
    else:
        for source, label in labels.items():
            if source in profiles and source not in issues:
                continue
            lines = []
            for row in issues.get(source, [])[:4]:
                page = f"第 {row['page']} 页 · " if row.get("page") else f"{row['row']} · " if row.get("row") else ""
                excerpt = " ".join(row["text"].split())
                lines.append(html.escape(page + excerpt[:140] + ("…" if len(excerpt) > 140 else "")))
            if len(issues.get(source, [])) > 4:
                lines.append(f"还有 {len(issues[source]) - 4} 处待核对，可展开技术细节。")
            st.html(f"<div><strong>{html.escape(label)}</strong>：以下原文未通过验收" +
                    "".join(f"<br><span>{line}</span>" for line in lines) + "</div>")
        if issues:
            st.caption("「重试待处理资料」只会重新处理未通过的文件。")
        if committed:
            st.caption(f"本批已入库 {len(committed)} 份资料。")
        unit_doubt_notice(atoms.values(), labels)
        unknown_unit_notice(atoms.values(), labels)
        pending_items(profiles.values(), labels)
        ready = [source for source in labels if source in profiles and source not in committed]
        if ready:
            picked = st.multiselect("已验收，可确认入库的资料", ready, default=ready, format_func=labels.__getitem__,
                                    key=f"intake-accepted-{folder.name}-{len(committed)}")
            job = library_publish.status(shared_root(), folder, state, picked,
                                         background_worker().progress(folder) is not None)
            with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                publish = st.button("确认已验收资料入库", disabled=not picked or job["kind"] == "running")
                if picked:
                    count = sum(atom["source"] in picked for atom in atoms.values())
                    st.caption(f"已选 {len(picked)} 份 · {count} 条信息")
            publication_feedback(folder, state, picked, job, publish)
        if ready:
            st.caption("已验收资料全部入库后，即可只放弃失败文件。")
        if st.button("只放弃失败文件", disabled=bool(ready)):
            confirm_discard_batch(folder, failed_only=True)
    resume_run(folder, state, label="重试待处理资料")


def intake_batch_page(folder):
    state = active_project(folder)
    phase = state["phase"]
    step = (4 if phase in {"evidence_review", "library_committed"} else
            3 if phase == "retrieve_queued" or state.get("retry") == "retrieve_queued" else 2)
    running = phase in jobs_mod.JOBS or background_worker().progress(folder) is not None
    pending_review = library_ingest.has_pending_review(state)
    committed = library_ingest.committed_sources(shared_root(), state) if pending_review else set()
    intake_header(INTAKE_STEPS[step - 1], step,
                  batch=None if phase == "library_committed" else folder, running=running,
                  partial=bool(committed))
    if running:
        st.caption(f"返回{library_label()}后，已经启动的处理会继续在后台运行。")
    duplicates = st.session_state.get("intake-duplicates")
    if duplicates and duplicates[0] == folder.name:
        st.warning("已跳过重复资料：" + "、".join(duplicates[1]))
    for source in state["sources"]:
        if skipped := state["books"].get(source["source"], {}).get("skipped_images"):
            st.info(f"「{source['label']}」已导入网页文字；跳过了 {skipped} 张图片，图片内容不读取。")
    if phase == "library_committed":
        if finish_local_save():
            st.session_state["route"] = "shared-library"
            st.rerun()
        return
    if phase == "evidence_review":
        _, audit, atoms, _ = retrieve.read_publication(folder, state["catalog_run"], allow_selection=False)
        st.markdown(f"**{len(state['sources'])} 份资料 · {len(atoms)} 条信息**")
        st.caption("新增 / 补充 / 重复数量将在入库时计算。")
        titles = source_titles(state)
        unit_doubt_notice(atoms.values(), titles)
        unknown_unit_notice(atoms.values(), titles)
        st.dataframe([{"标记": unit_mark(a), "信息": a["summary"], "来源": titles.get(a["source"], a["source"]),
                       "原文": validate.display_quote(a)} for a in atoms.values()], hide_index=True, width="stretch")
        pending_items(audit["profiles"], titles)
        with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center",
                          gap="small", key="intake-publish-actions"):
            with st.popover("下载"):
                page = partial(report.evidence_report, list(atoms.values()), titles, audit["status"])
                report_downloads(page, "retrieval", key="retrieval-" + folder.name)
                st.caption("确认入库后可下载可导入的数据包。")
            job = library_publish.status(shared_root(), folder, state, None,
                                         background_worker().progress(folder) is not None)
            publish = st.button("确认入库", type="primary", disabled=job["kind"] == "running")
        publication_feedback(folder, state, None, job, publish)
        return
    project_job_status(folder, state)
    if phase == "bibliography_review":
        bibliography_page(folder, state)
        extraction_form(folder, state, intake=True)
    elif phase == "blocked":
        if pending_review:
            paused_intake_review(folder, state, committed)
        else:
            extraction_form(folder, state, intake=True)


def shared_projects_page(*, create=False):
    root = shared_root()
    if warning := st.session_state.pop("archive-release-warning", None):
        st.warning(warning)
    if create:
        with st.container(key="project-create", gap="small"):
            project_back()
            st.header("新建研究项目", anchor=False)
            name = st.text_input("项目名称", max_chars=120, placeholder="例如：阿联酋石油经济研究")
            objective = st.text_area("研究问题", placeholder="希望研究什么问题？")
            path = archive_path_input(name, "new-archive") if not shared_online() else None
            has_key = bool(shared_deepseek_key())
            with ai_settings_panel("shared-project", key="project-ai-settings", has_deepseek_key=has_key) as (provider, settings):
                if provider == "deepseek" and not has_key:
                    st.caption("尚未保存 DeepSeek 密钥，创建后可在项目页设置。"
                               if not shared_online() else "创建项目后在项目页填写本项目的 DeepSeek API Key。")
            if st.button("创建研究项目", type="primary"):
                try:
                    if path is None:
                        pid = library_projects.create(root, name, objective, provider=provider, ai_settings=settings)
                    else:
                        pid = uuid4().hex
                        with archive.bind(pid, path):
                            library_projects.create(root, name, objective, provider=provider,
                                                    ai_settings=settings, project_id=pid)
                except (ValueError, OSError, Timeout) as exc:
                    st.error(str(exc))
                else:
                    st.session_state.pop("new-archive-edited", None)
                    save_and_rerun("shared-project/" + pid)
        return
    with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
        st.header("研究项目", anchor=False, width="content")
        st.button("新建研究项目", key="nav-new", type="primary",
                  on_click=st.session_state.update, kwargs={"route": "new"})
    with closing(storage.open_library(root / "research.db")) as db:
        projects = library_projects.list_projects(db)
        if not projects:
            st.info(f"还没有研究项目。点击「新建研究项目」开始研究，或前往{library_label()}添加资料。")
            st.button(f"前往{library_label()}", on_click=st.session_state.update,
                      kwargs={"route": "shared-library"})
        else:
            for row in projects:
                state = library_projects.read_state(db, row["id"])
                phase = state["phase"]
                done = phase in {"published", "analysis_published"}
                with st.container(horizontal=True, wrap=False, vertical_alignment="center",
                                  gap="xsmall", key="project-card-" + row["id"]):
                    st.html(f'<h3 class="project-list-name">{html.escape(row["name"])}</h3>'
                            f'<p class="project-list-question" title="{html.escape(row["objective"])}">'
                            f'{html.escape(row["objective"])}</p>', width="stretch")
                    st.badge(PHASES[phase], color="green" if done else "gray" if phase == "new" else "blue")
                    st.button("查看成果" if done else "继续研究",
                              key="shared-open-" + row["id"],
                              on_click=st.session_state.update, kwargs={"route": "shared-project/" + row["id"]})
                    project_menu(row["id"], state, key="list-menu-" + row["id"])


def project_back():
    st.button("← 研究项目", type="tertiary", on_click=st.session_state.update, kwargs={"route": "home"})


def project_menu(pid, state, *, key):
    with st.popover("⋯", help="项目管理", key=key):
        if st.button("删除研究项目", key="shared-delete-" + pid):
            delete_shared_project(pid, state)


@st.dialog("删除研究项目")
def delete_shared_project(pid, state):
    st.text(state["name"])
    st.caption("仅删除本项目的引用及成果记录；统一资料库与其他项目保持不变。")
    path = None
    if not shared_online():
        try:
            path = archive.lookup(pid)
            if path is not None:
                st.caption(f"原始资料文件夹将保留：{path}")
        except (OSError, ValueError, Timeout) as exc:
            st.warning(f"无法读取原始资料文件夹位置：{exc}")
    confirmed = st.checkbox("确认删除此研究项目")
    if st.button("确认删除", type="primary", disabled=not confirmed):
        try:
            library_projects.delete(shared_root(), pid, state["revision"])
        except (ValueError, OSError, Timeout) as exc:
            st.error(str(exc))
        else:
            if not shared_online():
                try:
                    archive.release(pid)
                except (ValueError, OSError, Timeout) as exc:
                    st.session_state["archive-release-warning"] = (
                        f"研究项目已删除，原始资料已保留，但无法完全释放文件夹归属"
                        f"{f'（{path}）' if path else ''}：{exc}。恢复访问后请检查 .project-id 标记。"
                    )
            save_and_rerun("home")


def archive_path_input(name, key):
    path_key = key + "-path"
    edited_key = key + "-edited"
    if path_key not in st.session_state:
        st.session_state[edited_key] = False
    if not st.session_state.get(edited_key):
        st.session_state[path_key] = archive.default_path(name)
    value = st.text_input("原始资料文件夹路径", key=path_key,
                          on_change=st.session_state.update, kwargs={edited_key: True})
    try:
        path = archive.validate_path(value)
        if path.is_dir() and any(path.iterdir()):
            st.caption("将在其中建立分类子文件夹，原有文件不动")
    except (OSError, ValueError):
        pass
    return value


def archive_panel(pid, state):
    with st.expander("原始资料分类文件夹"):
        try:
            folder = archive.lookup(pid)
            if folder is None:
                path = archive_path_input(state["name"], "archive-setup-" + pid)
                if st.button("建立资料文件夹", key="archive-create-" + pid):
                    with archive.bind(pid, path):
                        pass
                    st.rerun()
                return
            archive.check_folder(pid, folder)
        except (OSError, ValueError, Timeout) as exc:
            st.error(f"原始资料文件夹不可用：{exc}")
            return
        st.caption(f"文件保存在 {folder}；拖入文件仅用于归档，不会进入资料库。超过 200 MB 的文件请打开文件夹后复制。")
        if st.button("打开文件夹", key="archive-open-" + pid, disabled=sys.platform != "win32"):
            try:
                os.startfile(folder)
            except OSError as exc:
                st.error(f"无法打开文件夹：{exc}")
        if sys.platform != "win32":
            st.caption("当前系统不支持从应用打开文件夹，请使用上方路径自行打开。")
        for index, (category, extensions) in enumerate(archive.CATEGORIES.items()):
            st.subheader(category)
            if extensions:
                upload_key = f"archive-box-{pid}-{index}"
                with st.container(key=upload_key):
                    uploads = st.file_uploader(
                        f"拖入{category}文件（单个不超过 200 MB）", accept_multiple_files=True,
                        key=f"archive-upload-{pid}-{category}")
                    localize_uploader(upload_key, archive.MAX_BYTES)
                seen = st.session_state.setdefault(f"archive-seen-{pid}-{category}", set())
                for upload in uploads:
                    if upload.file_id in seen:
                        continue
                    try:
                        archive.save_file(folder, category, upload.name, upload.getvalue())
                    except (OSError, ValueError) as exc:
                        st.error(f"{upload.name}：{exc}")
                    seen.add(upload.file_id)
            else:
                with st.form("archive-links-" + pid, clear_on_submit=True):
                    links = st.text_area("粘贴网址，每行一个")
                    if st.form_submit_button("添加网址"):
                        try:
                            count = archive.add_links(folder, links)
                            st.success(f"已添加 {count} 个网址")
                        except (OSError, ValueError) as exc:
                            st.error(str(exc))
            try:
                entries = sorted(path.name for path in (folder / category).iterdir() if path.is_file())
            except OSError as exc:
                st.error(f"无法读取{category}文件夹：{exc}")
            else:
                st.caption("、".join(entries) if entries else "暂无文件")


def shared_project_page(pid):
    root = shared_root()
    try:
        folder = library_projects.folder_for(root, pid)
        with closing(storage.open_library(root / "research.db")) as db:
            state = library_projects.read_state(db, pid)
        folder.mkdir(parents=True, exist_ok=True)
        if state.get("catalog_run") and not (folder / "output").is_dir():
            state = library_projects.restore_project(root, pid)
    except (ValueError, OSError, Timeout) as exc:
        st.error(str(exc))
        return
    phase = state["phase"]
    with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
        project_back()
        project_menu(pid, state, key="project-menu-" + pid)
    st.header(state["name"], anchor=False)
    st.text(state["objective"])
    if not shared_online():
        archive_panel(pid, state)
    project_connection(folder, state)

    steps = ("相关信息", "信息综合", "情报分析")
    synthesis_phases = {"synthesis_queued", "publish_queued"}
    # Only a blocked project is defined by its retry marker.
    retry = (state.get("retry") or "") if phase == "blocked" else ""
    default = steps[2] if phase.startswith("analysis_") or retry.startswith("analysis_") else (
        steps[1] if phase in {"draft_review", "published", *synthesis_phases} or retry in synthesis_phases
        else steps[0])
    step_key = f"project-step-{pid}-{phase}"
    if st.session_state.get("active-project-step-key") != step_key:
        previous = st.session_state.get("active-project-step-key")
        if previous:
            st.session_state.pop(previous, None)
        st.session_state["active-project-step-key"] = step_key
    active = st.session_state.get(step_key, default)
    run = state.get("catalog_run")
    with closing(storage.open_library(root / "research.db")) as db:
        frozen_count = db.execute("SELECT count(*) FROM selections WHERE project_id=? AND run_id=?",
                                  (pid, run)).fetchone()[0]
    selection_job = library_projects.SELECTION_JOB
    statuses = (
        "已暂停" if retry == selection_job else "进行中" if phase == selection_job else
        f"已选 {frozen_count} 条" if run else "未开始",
        "已暂停" if retry in synthesis_phases else "待复核" if phase == "draft_review" else
        "进行中" if phase in synthesis_phases else "已完成" if state["history"] else "未开始",
        "已暂停" if retry.startswith("analysis_") else "待确认" if phase == "analysis_review" else
        "进行中" if phase in RUNNING and phase.startswith("analysis_") else
        "已完成" if state.get("analysis_history") else "未开始",
    )
    with st.container(key="project-steps"):
        for index, (column, step, status) in enumerate(zip(st.columns(3), steps, statuses), 1):
            with column.container(horizontal=True, vertical_alignment="center", gap="medium",
                                  key=f"project-step-{'active' if step == active else 'inactive'}-{index}"):
                st.button(f"{index} {step}", type="tertiary", key=f"project-step-button-{index}",
                          on_click=st.session_state.update, kwargs={step_key: step})
                color = {"未开始": "gray", "已暂停": "orange", "已完成": "green"}.get(status, "blue")
                st.badge(status, color="green" if status.startswith("已选") else color)
    if active == steps[0]:
        project_selection(root, folder, state, step_key)
    elif active == steps[1]:
        if not state.get("catalog_run"):
            st.info("请先查找并确认相关信息。")
            st.button("前往相关信息", key="synthesis-select-first", on_click=st.session_state.update,
                      kwargs={step_key: "相关信息"})
        elif phase == "draft_review":
            draft_view(folder, state)
        elif phase in synthesis_phases:
            project_job_status(folder, state)
        elif retry in synthesis_phases:
            project_job_status(folder, state)
            back = ("返回已选信息", partial(transition, folder, state, "evidence_review", error=None))
            if state.get("error_type") != "CheckpointCorrupt":
                resume_run(folder, state, back=back)
            elif st.button(back[0], type="primary"):
                back[1]()
        history = state["history"]
        if history and phase != "draft_review":
            index = len(history) - 1
            reused = next((i for i, row in enumerate(history) if row["synth_run"] == state.get("reused_delivery")), None)
            if reused is not None and phase == "published":
                index = reused
                st.info(f"综合设置、已选信息和书目与第 {reused + 1} 次交付完全相同，已直接沿用该交付稿："
                        "没有重新生成，也没有调用 AI。如需生成新稿，请修改综合目标或其他综合设置后再发起。")
            if len(history) > 1:
                index = st.selectbox("已交付综合", range(len(history)), index=index,
                                     format_func=partial(run_label, history))
            st.caption(jobs_mod.calls_total_text(state))
            draft_view(folder, dict(state, **history[index]), current=state)
        elif state.get("catalog_run") and phase in {"evidence_review", "published", "analysis_published"}:
            synthesis_setup_form(folder, state)
    else:
        if not state.get("catalog_run"):
            st.info("请先查找并确认相关信息，无需先完成信息综合。")
            st.button("前往相关信息", key="analysis-select-first", on_click=st.session_state.update,
                      kwargs={step_key: "相关信息"})
        else:
            analysis_page(folder, state)


def save_ai_service(folder, state, scope, current):
    provider, settings = selected_ai_settings(scope, available_providers(), current)
    try:
        library_projects.set_ai_service(shared_root(), folder.name, state["revision"], provider, settings)
    except (ValueError, OSError, Timeout) as exc:
        shared_write_warning(exc)


def project_ai_settings(folder, state):
    """The idle project's service, model and effort; a change is saved at once for the next run."""
    current = state["provider"], state["ai_settings"]
    # The revision in the widget keys makes the controls follow the stored service after any other change.
    scope = f"project-ai-{folder.name}-{state['revision']}"
    has_key = current[0] != "deepseek" or bool(credential("deepseek", folder))
    with ai_settings_panel(scope, key="project-page-ai-" + folder.name, current=current, has_deepseek_key=has_key,
                           connection=False, on_change=partial(save_ai_service, folder, state, scope, current)
                           ) as (provider, _):
        # A connected project needs only the three controls.
        if provider in projects_mod.SUBSCRIPTIONS and subscription_login_error(provider):
            subscription_connection(provider, "shared-" + folder.name)
        elif not has_key and st.button("输入 DeepSeek API Key"):
            project_key_dialog(folder)


def project_connection(folder, state):
    provider = state["provider"]
    if state["phase"] == "blocked":
        show_service_changes(state.get("service_changes", []))
    elif state["phase"] not in RUNNING:
        project_ai_settings(folder, state)
        return
    blocked = state["phase"] == "blocked"
    # A paused run states its cause once, in its own notice, and keeps the login and key actions beside its resume button.
    if provider in projects_mod.SUBSCRIPTIONS:
        if not blocked and subscription_login_error(provider):
            service_caption(state, status="待登录")
            subscription_connection(provider, "shared-" + folder.name)
        return

    active_provider = project_provider(state)
    key = credential("deepseek", folder)
    auth_error = blocked and active_provider == "deepseek" and state.get("error_type") == "ModelAuthError"
    if not auth_error and not key:
        service_caption(state, status="待配置")
        if st.button("输入 DeepSeek API Key"):
            project_key_dialog(folder)


@st.dialog("确认研究范围")  # Only opened when the researcher limited the scope.
def confirm_project_scope(folder, state, scope, names, count, calls):
    st.text(state["objective"])
    st.caption(f"本次范围含 {count} 条有效信息，预计调用 AI {calls} 次。")
    for key, label in (("query", "关键词"), ("source", "资料来源"), ("category", "信息分类"), ("period", "数据期间")):
        if key in scope:
            labeled_text(label, names[scope[key]] if key == "source" else scope_label(scope[key]))
    with st.container(horizontal=True, horizontal_alignment="right", gap="small"):
        if st.button("取消", key="project-scope-cancel"):
            st.rerun()
        if st.button("确认并提交", key="project-scope-confirm", type="primary"):
            st.session_state["confirmed-project-scope"] = (folder.name, state["revision"], scope)
            st.rerun()


def scope_label(value):
    return "全部" if value is None else "未标明" if value == "unknown" else value


def submit_selection(folder, state, scope):
    key = credential(state["provider"], folder)
    if state["provider"] == "deepseek" and not key:
        project_key_dialog(folder)
    elif state["provider"] != "deepseek" or deepseek_preflight(key):
        queue_shared(folder, key, library_projects.queue_selection, state, scope, "研究者确认范围")


def add_material(pid, label="补充研究资料", key="project-add-material", button_type="tertiary"):
    if st.button(label, key=key, type=button_type):
        st.session_state.update(route="shared-intake", library_return_project=pid)
        st.rerun()


def library_source_titles(root):
    """(path, title) of each current library source: bibliography title, else the uploaded label."""
    with closing(storage.open_library(root / "research.db")) as db:
        return db.execute("SELECT s.path,coalesce(nullif(json_extract(s.metadata,'$.bibliography.title.value'),''),"
                          "nullif(json_extract(s.metadata,'$.label'),''),s.path) FROM source_versions s "
                          "JOIN sources d ON d.current_hash=s.hash ORDER BY s.path").fetchall()


def project_selection(root, folder, state, step_key):
    phase = state["phase"]
    pid = folder.name
    with closing(storage.open_library(root / "research.db")) as db:
        total = db.execute("SELECT count(*) " + search.CURRENT).fetchone()[0]
    sources = library_source_titles(root)
    if not total:
        st.info("资料库暂无有效信息。请先添加资料，再查找相关信息。"
                if not state.get("catalog_run") else "当前资料库没有有效信息，已选定的研究信息仍可使用。")
        if not state.get("catalog_run"):
            add_material(pid, "添加资料", "project-empty-add-material", "primary")
    selection_job = library_projects.SELECTION_JOB
    # Created before the pause block so its menu stays with the controls, not under the block's actions.
    controls = st.container(horizontal=True, vertical_alignment="center", gap="xsmall")
    if phase == selection_job or (phase == "blocked" and state.get("retry") == selection_job):
        project_job_status(folder, state)
        if phase == "blocked":
            resume_run(folder, state, back=("返回相关信息", partial(
                transition, folder, state, state["selection_request"]["return_phase"])))
    run = state.get("catalog_run")
    selectable = bool(total) and phase in {"new", "evidence_review", "published", "analysis_published"}
    update_key = "project-update-" + pid
    if selectable and (not run or st.session_state.get(update_key)):
        submit = st.session_state.pop("confirmed-project-scope", None)
        if submit and submit[:2] == (pid, state["revision"]):
            st.session_state.pop(update_key, None)
            submit_selection(folder, state, submit[2])
        summary = controls.empty()
        names = dict(sources)
        with controls.popover("限定范围"):
            query = st.text_input("限定关键词", help="留空不做关键词预筛选。")
            source = st.selectbox("限定资料来源", [None, *names], format_func=lambda p: names.get(p, "全部"))
            with closing(storage.open_library(root / "research.db")) as db:
                categories = search.current_values(db, "information_type")
                periods = search.current_values(db, "reference_period")
            category = st.selectbox("限定信息分类", [None, *categories], format_func=scope_label)
            period = st.selectbox("限定数据期间", [None, *periods], format_func=scope_label)
        scope = {k: v for k, v in dict(query=query, source=source, category=category, period=period).items() if v}
        with closing(storage.open_library(root / "research.db")) as db:
            matching = search.query_library(db, **scope)
        calls = selection_mod.estimated_calls({atom["id"]: atom for _, atom in matching})
        label = "限定范围" if scope else "全部有效信息"
        summary.markdown(f"{label} · {len(matching)} 条 · 预计调用 AI {calls} 次" if matching else
                         f"{label} · 0 条 · 没有匹配的信息，请调整限定范围",
                         help="复用、漏项补查和重试会影响实际调用次数。")
        if controls.button("更新相关信息" if run else "开始查找相关信息", type="secondary" if run else "primary",
                           disabled=not matching):
            if scope:
                confirm_project_scope(folder, state, scope, names, len(matching), calls)
            else:
                st.session_state.pop(update_key, None)
                submit_selection(folder, state, scope)
    if not run:
        with controls.popover("更多"):
            add_material(pid)
    else:
        plan, audit, atoms, _ = library_projects.read_selection(root, pid, run)
        execution = state.get("selection_execution") or {}
        if execution.get("run") == run:
            show_service_changes(execution.get("service_changes", []))
        titles = dict(sources)
        unit_doubt_notice(atoms.values(), titles)
        rows = [{"标记": unit_mark(a), "信息": a["summary"], "分类": a.get("information_type", ""),
                 "来源": titles.get(a["source"], a["source"])}
                for a in atoms.values()]
        atom_list = list(atoms.values())
        picked = st.dataframe(rows, hide_index=True, width="stretch", key="selection-result-" + run,
                              on_select="rerun", selection_mode="single-row")["selection"]["rows"]
        if picked:
            st.caption("原文")
            st.text(validate.display_quote(atom_list[picked[0]]))
        pending_items(audit["profiles"], titles)
        with st.container(horizontal=True, horizontal_alignment="right", gap="small"):
            with st.popover("下载"):
                report_downloads((folder / "output" / run / "report.html").read_bytes(),
                                 "selection", key="selection-" + run)
                transfer_download("workspace", "selection-data-" + run)
            with st.popover("更多"):
                if st.button("未选入的信息及排除理由", type="tertiary"):
                    excluded_information(root, plan["selection"], titles)
                if selectable:
                    st.button("更新相关信息…", type="tertiary", on_click=st.session_state.update,
                              kwargs={update_key: True})
                add_material(pid)
                st.button("情报分析", type="tertiary", on_click=st.session_state.update, kwargs={step_key: "情报分析"})
            st.button("下一步：信息综合", type="primary", on_click=st.session_state.update,
                      kwargs={step_key: "信息综合"})


LIBRARY_RELATIONS = increments.LABELS | {"new": "新增", "supplement": "补充", "duplicate": "重复"}
PENDING_NOTE = ("「待判断」表示系统没能确认这条信息与已有资料的关系（例如候选范围不足以断定是否全新，或缺少可比对的同指标信息）。"
                "信息已入库，可检索、可选证、可进综合，仅作参考上下文，不阻塞后续步骤，无需逐条处理。")


def completed_intake_result(db, batch):
    prefix = f"sources/{batch}/%"
    count = db.execute("SELECT count(*) FROM source_versions WHERE path LIKE ?", (prefix,)).fetchone()[0]
    groups = dict(db.execute(
        "SELECT coalesce(json_extract(i.payload,'$.relation'),'pending'),count(*) "
        "FROM atom_versions v JOIN source_versions s ON s.hash=v.source_hash "
        "JOIN increments i ON i.target_hash=v.hash WHERE s.path LIKE ? GROUP BY 1", (prefix,)))
    relations = ("new", "supplement", "duplicate")
    ordered = [*relations, *(relation for relation in groups if relation not in relations)]
    totals = " · ".join(f"{LIBRARY_RELATIONS[relation]} {groups.get(relation, 0):,} 条" for relation in ordered)
    with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="top",
                      gap="small", wrap=False, key="completed-intake-banner"):
        with st.container(gap="xxsmall"):
            st.markdown(f"**资料已成功入库**　{count:,} 份资料 · {sum(groups.values()):,} 条信息")
            st.caption(totals)
            if groups.get("pending"):
                st.caption(PENDING_NOTE)
        with st.popover("下载研究成果"):
            rows = db.execute(
                "SELECT v.payload,s.metadata FROM atom_versions v JOIN source_versions s "
                "ON s.hash=v.source_hash WHERE s.path LIKE ? ORDER BY s.path,v.claim_id,v.hash", (prefix,)).fetchall()
            atoms = [json.loads(payload) for payload, _ in rows]
            titles = {atom["source"]: json.loads(metadata).get("bibliography", {}).get("title", {}).get("value")
                      or json.loads(metadata).get("label", atom["source"])
                      for atom, (_, metadata) in zip(atoms, rows)}
            profiles = [json.loads(metadata)["acceptance"]["profile"]["status"] for (metadata,) in
                        db.execute("SELECT metadata FROM source_versions WHERE path LIKE ?", (prefix,))]
            status = "provisional" if "provisional" in profiles else "passed"
            report_downloads(partial(report.evidence_report, atoms, titles, status), "retrieval",
                             key="completed-retrieval-" + batch)
            transfer_download("library", "completed-data-" + batch)
        st.button("×", key="close-intake-result", type="tertiary", help="关闭入库结果",
                  on_click=st.session_state.pop, args=("completed_intake", None))


def selected_library_row(table, records, identity, key, *, column_config=None):
    # A filter, page or version change gives the selection a new row mapping.
    key += "-" + common.key(identity)
    selected = st.dataframe(table, hide_index=True, width="stretch", key=key, on_select="rerun",
                            selection_mode="single-row", column_config=column_config)["selection"]["rows"]
    return records[selected[0]] if selected else None


def library_sources_page(db, sources, intake_label):
    if not sources:
        st.info(f"资料库尚无资料。请点击上方「{intake_label}」开始。")
        return
    counts = dict(db.execute("SELECT source_hash,count(DISTINCT claim_id) FROM atom_versions GROUP BY source_hash"))
    table = [{"资料名称": title, "信息条数（含历史）": counts.get(digest, 0),
              "状态": "已启用" if active else "已停用"} for digest, _, title, active in sources]
    selected = selected_library_row(table, sources, sources, "library-sources")
    if selected is None:
        return
    digest, _, title, active = selected
    source_id, _, metadata = library_admin.source_version(db, digest)
    with st.container(border=True):
        st.subheader(title)
        st.caption("资料验收入库后仅保留原子信息、引文和来源信息。")
        st.dataframe([{"字段": LABELS.get(k, k), "内容": v.get("value") or "未填写"}
                      for k, v in metadata.get("bibliography", {}).items()],
                     hide_index=True, width="stretch")
        with st.expander("修订资料信息"):
            with st.form("book-revision-" + digest, border=False):
                types = list(SOURCE_FORMS)
                source_type = metadata.get("source_type")
                source_type = st.selectbox("资料类型", types,
                    index=types.index(source_type if source_type in types else "other"),
                    format_func=lambda k: SOURCE_FORMS[k][0])
                fields = metadata.get("bibliography", {})
                values = {k: st.text_input(LABELS.get(k, k), value=fields.get(k, {}).get("value", ""))
                          for k in host.FIELDS}
                reason = st.text_input("资料信息修订依据")
                if st.form_submit_button("保存资料信息"):
                    library_change(library_admin.update_book, db, digest, values, source_type, reason)
        with st.form("source-availability-" + digest, border=False):
            confirmed = st.checkbox("确认改变启用状态，已选定的研究不受影响")
            if st.form_submit_button("停用资料" if active else "重新启用资料"):
                if confirmed:
                    library_change(library_admin.set_source_active, db, source_id, None if active else digest)
                else:
                    st.warning("请先确认。")


def library_search_page(db, sources, atom_count, intake_label):
    if not atom_count:
        st.info(f"资料库尚无有效信息。请点击上方「{intake_label}」，入库后可在此检索。")
        return
    reset_page = dict(on_change=st.session_state.update, kwargs={"library-page": 1})
    query = st.text_input("搜索信息", placeholder="输入关键词，查找已入库信息",
                          label_visibility="collapsed", **reset_page)
    names = {path: title for _, path, title, _ in sources}
    categories = search.current_values(db, "information_type")
    source_col, category_col, relation_col = st.columns(3)
    optional_filter = dict(index=None, label_visibility="collapsed", **reset_page)
    source = source_col.selectbox("资料来源", list(names), format_func=names.get,
                                  placeholder="资料来源", **optional_filter)
    category = category_col.selectbox("信息分类", categories, placeholder="信息分类", **optional_filter)
    relation = relation_col.selectbox("信息关系", list(LIBRARY_RELATIONS), format_func=LIBRARY_RELATIONS.get,
                                      placeholder="信息关系", **optional_filter)
    if relation == "pending":
        st.caption(PENDING_NOTE)
    filters = dict(query=query, source=source, category=category or "全部", relation=relation)
    total = search.count_library(db, **filters)
    if not total:
        st.info("没有匹配的信息，请调整搜索条件。")
        return

    page_size = 100
    pages = (total + page_size - 1) // page_size
    page = min(st.session_state.get("library-page", 1), pages)
    offset = (page - 1) * page_size
    rows = search.query_library(db, **filters, limit=page_size, offset=offset)
    if not rows:
        return
    deltas = {v: json.loads(payload) for v, payload in db.execute(
        "SELECT target_hash,payload FROM increments WHERE target_hash IN (" +
        ",".join("?" for _ in rows) + ")", [v for v, _ in rows])}
    results = []
    for version, atom in rows:
        delta = deltas.get(version, {})
        results.append({"信息": atom["summary"], "分类": atom.get("information_type", ""),
                        "来源": names.get(atom["source"], atom["source"]),
                        "信息关系": LIBRARY_RELATIONS.get(delta.get("relation", "pending"), "待判断"),
                        "原文": validate.display_quote(atom),
                        "新增内容": delta.get("increment", "")})
    selected = selected_library_row(results, rows, [filters, page, [v for v, _ in rows]], "library-results",
                                    column_config={"原文": st.column_config.TextColumn(width=240)})
    with st.container(horizontal=True, vertical_alignment="center", gap="small", key="library-pagination"):
        st.button("上一页", disabled=page == 1, on_click=st.session_state.update,
                  kwargs={"library-page": page - 1})
        st.caption(f"第 {page} / {pages} 页 · 共 {total} 条信息", width="content")
        st.button("下一页", disabled=page == pages, on_click=st.session_state.update,
                  kwargs={"library-page": page + 1})
    if selected is not None:
        version, atom = selected
        library_atom_actions(db, version, atom, dict(rows), names)


def library_atom_actions(db, version, atom, by_version, names):
    def choose(action):
        st.session_state["library-atom-action"] = (version, action)

    with st.container(border=True):
        st.markdown("#### " + atom["summary"])
        st.text(validate.display_quote(atom))
        with st.container(horizontal=True, gap="small"):
            st.button("修订内容", on_click=choose, args=("revise",))
            st.button("撤回此信息", on_click=choose, args=("withdraw",))
            with st.popover("更多"):
                st.button("核验", on_click=choose, args=("verify",))
                st.button("同源记录", on_click=choose, args=("origin",))
        target, action = st.session_state.get("library-atom-action", (None, None))
        if target != version:
            return
        if action == "revise":
            with st.form("revise-" + version):
                summary = st.text_area("信息摘要", atom["summary"])
                reason = st.text_input("修订依据")
                if st.form_submit_button("保存修订"):
                    library_change(library_admin.revise_atom, db, version, {"summary": summary}, reason)
        elif action == "withdraw":
            with st.form("withdraw-" + version):
                reason = st.text_input("撤回依据")
                confirmed = st.checkbox("确认撤回当前信息，保留历史版本")
                if st.form_submit_button("撤回信息"):
                    if confirmed:
                        library_change(library_admin.withdraw_atom, db, version, reason)
                    else:
                        st.warning("请先确认。")
        elif action in {"verify", "origin"}:
            def label(v):
                item = by_version[v]
                return item["summary"] + " · " + names.get(item["source"], item["source"])

            if action == "verify":
                with st.form("verify-" + version):
                    related = [v for v in by_version if v != version]
                    status = st.selectbox("核验结果", list(VERIFICATION_LABELS), format_func=VERIFICATION_LABELS.get)
                    supporting = st.multiselect("支持信息（本页）", related, format_func=label)
                    contradicting = st.multiselect("反驳信息（本页）", related, format_func=label)
                    reason = st.text_area("核验依据")
                    if st.form_submit_button("保存核验"):
                        library_change(library_admin.record_verification, db, version, status, supporting, contradicting, reason)
            else:
                with st.form("origin-" + version):
                    members = st.multiselect("同源信息（本页）", list(by_version), default=[version], format_func=label)
                    reference = st.text_input("明确原始出处")
                    retract = st.checkbox("撤回所选同源关联")
                    reason = st.text_area("同源判断依据")
                    if st.form_submit_button("保存同源记录"):
                        library_change(library_admin.record_origin, db, members, None if retract else reference, reason)


def shared_catalog_page():
    root = shared_root()
    with st.container(key="shared-catalog", gap="small"):
        with st.container(horizontal=True, gap="medium", vertical_alignment="center", key="shared-catalog-header"):
            st.title(library_label(), width="content")
            if not shared_online() and st.button("导入研究数据", key="transfer-import"):
                import_research_data()
            with st.popover("导出研究数据"):
                transfer_download("library", "catalog-data-library", label="仅资料 ZIP")
                transfer_download("workspace", "catalog-data-workspace", label="完整工作区 ZIP")
            pending = any(projects_mod.UUID.fullmatch(p.parent.name) for p in (root / ".intake").glob("*/state.json"))
            intake_label = "继续处理资料" if pending else "添加资料"
            st.button(intake_label, key="nav-shared-intake", type="primary",
                      on_click=st.session_state.update, kwargs={"route": "shared-intake"})
        if result := st.session_state.pop("transfer-result", None):
            st.success("研究数据导入成功。")
            import_counts(result)
        if project := st.session_state.get("library_return_project"):
            if st.button("返回原研究项目"):
                st.session_state.pop("library_return_project", None)
                st.session_state.pop("completed_intake", None)
                st.session_state["route"] = "shared-project/" + project
                st.rerun()
        with closing(storage.open_library(root / "research.db")) as db:
            if batch := st.session_state.get("completed_intake"):
                completed_intake_result(db, batch)
            source_count = db.execute("SELECT count(*) FROM sources WHERE current_hash IS NOT NULL").fetchone()[0]
            atom_count = search.count_library(db)
            st.caption(f"{source_count:,} 份资料 · {atom_count:,} 条信息")
            find, manage = st.tabs(["信息检索", "资料管理"], key="library-view", on_change="rerun")
            source_sql = (
                "SELECT s.hash,s.path,coalesce(nullif(json_extract(s.metadata,'$.bibliography.title.value'),''),"
                "nullif(json_extract(s.metadata,'$.label'),''),s.path),d.current_hash=s.hash "
                "FROM source_versions s JOIN sources d ON d.id=s.source_id")
            if find.open:
                with find:
                    sources = db.execute(source_sql + " WHERE d.current_hash=s.hash ORDER BY s.path").fetchall()
                    library_search_page(db, sources, atom_count, intake_label)
            if manage.open:
                with manage:
                    sources = db.execute(source_sql + " ORDER BY s.path").fetchall()
                    library_sources_page(db, sources, intake_label)


if shared_online():
    previous = st.session_state.get("route")
    if not finish_local_save():
        st.stop()
    if st.session_state.get("route") != previous:
        st.rerun()

sidebar()
if in_project and st.session_state.get("last_route") != route:
    # Reapply the entry preference when the browser remembers a manually expanded sidebar.
    st.html("""
    <script>
    requestAnimationFrame(() => {
        const button = document.querySelector('[data-testid="stSidebarCollapseButton"] button[aria-expanded="true"]');
        if (button) button.click();
    });
    </script>
    """, unsafe_allow_javascript=True)
st.session_state["last_route"] = route
# Confirmations set just before a rerun, which would otherwise discard them.
if notice := st.session_state.pop("notice", None):
    st.toast(notice, icon=":material/check_circle:")

if route == "shared-intake":
    shared_intake_page()
elif route.startswith("intake/") and projects_mod.UUID.fullmatch(route[7:]):
    intake_batch_page(shared_root() / ".intake" / route[7:])
elif route.startswith("shared-project/") and projects_mod.UUID.fullmatch(route[15:]):
    with st.container(key="project-interface", gap="small"):
        shared_project_page(route[15:])
elif route == "shared-library":
    shared_catalog_page()
elif route == "new":
    with st.container(key="project-interface", gap="small"):
        shared_projects_page(create=True)
else:
    with st.container(key="project-interface", gap="small"):
        shared_projects_page()
